"""
管理员后台路由（审计修复#23：从 server.py 拆出）
"""
import asyncio
import json
import re
import threading
import time
import uuid
import ipaddress
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from auth import require_admin
from redact import scrub_credentials  # P1-1（2026-12-17）：模块级导入——此前 10 处
# except 分支调用未导入的 scrub_credentials，DB 故障时 NameError 被 FastAPI 兜成 500，
# 设计好的 503/502 语义与「上游错误脱敏」层全部失效（发布门禁审核 P1-1）。
from chat_engine import classify_llm_error
from config.settings import (REASONING_EFFORT_LEVELS, get_llm_config,
                             load_model_configs)
from diagnostics import build_diagnostics_package  # N3：诊断包内核
from engine.identities import invalidate_identities_cache
from engine.grouprun import (MODERATOR_PROMPT_KEY, get_moderator_prompt_override,
                             DISPATCH_AGENT_PROMPT_KEY, get_dispatch_agent_prompt_override)
from engine.prompts import MODERATOR_PROMPT, DISPATCH_AGENT_PROMPT
from engine.strategy import (DEFAULT_STRATEGY, get_global_strategy,
                             get_client_display_options)
from monitor.db import parse_json_field, query, async_write, sync_write
from state import active_sessions, session_messages, state_lock

router = APIRouter()
# 2026-10-06 复核（同类路径扫描）：14 个原 async def、体内无 await 却直呼同步
# DB 的处理器已改同步 def（FastAPI 线程池执行），防 sqlite 锁等待冻结事件循环
# 卡死 SSE 流（监控面板轮询的 llm-traces/alerts/anomaly 正在其中）。仍在
# async 的（available_models/alerts-recheck 等）均因确实有 await，保持原状。

# ═══ P2-8：诊断包导出限流（1 次/小时）═══
_DIAG_EXPORT_WINDOW = 3600.0   # 1 小时
_DIAG_EXPORT_MAX = 1           # 每窗口 1 次
diag_export_ts: dict[str, list[float]] = {}
_diag_export_lock = threading.Lock()


def _throttle_diag_export(ip: str) -> None:
    """P2-8：限制单 IP 诊断包导出频率，防止日志被批量刷取。"""
    now = time.time()
    with _diag_export_lock:
        ts = [t for t in diag_export_ts.get(ip, []) if now - t < _DIAG_EXPORT_WINDOW]
        if len(ts) >= _DIAG_EXPORT_MAX:
            raise HTTPException(429, "诊断包导出过于频繁，请 1 小时后再试")
        ts.append(now)
        diag_export_ts[ip] = ts
        # 过期条目修剪
        if len(diag_export_ts) > 256:
            for _k in [_k for _k, _v in diag_export_ts.items()
                       if not any(now - _t < _DIAG_EXPORT_WINDOW for _t in _v)]:
                diag_export_ts.pop(_k, None)


# ═══ 管理员后台 API ═══

def _mask_key(key: str) -> str:
    """P1-4 修复：API Key 脱敏（仅前3位），编辑弹窗保存时后端自动沿用原值"""
    key = key or ""
    if len(key) > 6:
        return key[:3] + "***"
    return "***" if key else ""


def _assert_not_internal_url(url: str) -> None:
    """P1-3 修复：SSRF 防护——禁止访问内网 IP/链路本地/元数据地址。

    回环地址（127.0.0.1 / ::1 / localhost）豁免端口白名单（测试场景需动态端口）；
    非回环地址仅允许 80/443，并做内网/链路本地/保留地址检查。
    """
    # P1-1：端口白名单（回环地址豁免，测试场景用动态端口）
    ALLOWED_PORTS = {80, 443}
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except Exception:
        raise HTTPException(400, "Base URL 格式无效")
    if hostname not in ("127.0.0.1", "::1", "localhost"):
        if port is not None and port not in ALLOWED_PORTS:
            raise HTTPException(400, f"Base URL 端口 {port} 不在允许范围内")
        if hostname:
            try:
                import socket as _socket
                addr_info = _socket.getaddrinfo(hostname, port or 80)
                for family, type_, proto, canonname, sockaddr in addr_info:
                    ip = sockaddr[0]
                    ip_obj = ipaddress.ip_address(ip)
                    if ip_obj.is_private or ip_obj.is_link_local or ip_obj.is_reserved:
                        raise HTTPException(400, "Base URL 不允许指向内网/链路本地/保留地址")
            except HTTPException:
                raise
            except Exception:
                pass


def _assert_persona_clean(text: str) -> None:
    """人设/模板正文的脱敏闸门：含底层模型名即 400 拒绝。

    原为 `admin_save_model` 的内联判断，N11 抽出供「模型人设」与「人设模板正文」
    两处共用 —— 模板最终会写进 persona 字段，闸门必须一致，否则成了绕过口。
    """
    if not text:
        return
    # 2026-10-06 复核：匹配核心收敛到 chat_engine.find_forbidden_token（与
    # skills.check_clean 共用同一实现，闸门口径不可能漂移）。
    from chat_engine import find_forbidden_token
    hit = find_forbidden_token(text)
    if hit:
        raise HTTPException(400, f"人设内容包含模型名「{hit}」，为保护匿名体系已拒绝保存")


@router.get("/api/admin/models", dependencies=[Depends(require_admin)])
def admin_list_models():
    """列出所有模型配置（api_key 脱敏）"""
    # 2026-10-03：补次级排序键 id（sort_order 可并列，并列顺序不稳定——详见 settings.load_model_configs 注释）
    rows = query("SELECT * FROM model_configs ORDER BY sort_order, id")
    models = []
    for r in rows:
        d = dict(r)
        d["api_key"] = _mask_key(d.get("api_key"))
        models.append(d)
    return {"models": models}


async def _resolve_api_key(req: dict) -> str:
    """P1-12 拆分：解析请求中的 API Key。

    传空 / 掩码 / `__UNCHANGED__` 时沿用库中该模型已存的 Key（与 POST /api/admin/models
    保存时的脱敏口径一致，避免把掩码当密钥发出去）。
    """
    api_key = str(req.get("api_key") or "")
    if not api_key or api_key == "__UNCHANGED__" or "***" in api_key:
        model_id = str(req.get("id") or "")
        # 2026-10-13（P1-22）：async 处理器内同步查询会冻结事件循环——卸载到线程池。
        rows = (await asyncio.to_thread(
            query, "SELECT api_key FROM model_configs WHERE id=?", (model_id,))
            if model_id else [])
        api_key = (rows[0]["api_key"] if rows else "") or ""
    if not api_key:
        raise HTTPException(400, "缺少 API Key（该模型尚未保存 Key，请先填写再拉取）")
    return api_key


def _build_models_url(base_url: str) -> str:
    """P1-12 拆分：Base URL 已含 /models 时不再重复拼接（否则 /v1/models/models → 404
    且被 404 提示误导向「该服务不提供 /models」）。"""
    url = base_url.rstrip("/")
    if not url.endswith("/models"):
        url += "/models"
    return url


async def _fetch_openai_models(url: str, api_key: str) -> list[str]:
    """P1-12 拆分：向上游请求模型列表，返回规范化 id 列表。

    失败按 502 返回可读原因（连接失败 / 上游状态码 / 非 OpenAI 格式）。
    """
    import httpx  # 局部导入，避免顶层多一份重依赖
    try:
        # 必须 async：同步 client 会阻塞事件循环（第十一轮 P0 同类教训）
        # F2 修复：与前端 45s 超时留出明确余量——此前后端最坏 (10+20)s 与前端 30s
        # 完全重叠，慢上游会「前端报超时、后端其实成功」的用户可见假失败
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=8.0, read=15.0, write=10.0, pool=10.0)) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
    except Exception as e:
        raise HTTPException(502, f"连接失败：{scrub_credentials(str(e))[:140]}")
    if resp.status_code != 200:
        # 实测：部分服务不提供 /models（404），其余返回 OpenAI 格式列表——
        # 不支持的服务给可执行提示，而不是让用户对着裸 404 猜
        hint = ("（该服务不提供 /models 列表，请手动填写模型名；"
                "或检查 Base URL 是否已含 /models）") if resp.status_code in (404, 405) else ""
        raise HTTPException(502, f"上游返回 {resp.status_code}{hint}：{(resp.text or '')[:140]}")
    try:
        data = resp.json()
        ids = [str(m.get("id")) for m in (data.get("data") or [])
               if isinstance(m, dict) and m.get("id")]
    except Exception:
        raise HTTPException(502, "上游返回不是 OpenAI 格式的模型列表（缺 data[].id）")
    return sorted(ids)


@router.post("/api/admin/models/available", dependencies=[Depends(require_admin)])
async def admin_available_models(req: dict):
    """2026-10-03 用户需求：查询上游 OpenAI 兼容 `{base_url}/models`，供模型管理下拉选择。

    API 一律按 OpenAI 接口处理：`GET {base_url}/models` + `Authorization: Bearer <key>`
    （base_url 已含 /v1 之类前缀，故只拼 `/models`）。

    req: `{base_url, api_key?, id?}`。api_key 传空 / 掩码 / `__UNCHANGED__` 时沿用库中
    该模型已存的 Key（与 POST /api/admin/models 保存时的脱敏口径一致，避免把掩码当密钥发出去）。
    只读探测、不写库；失败按 502 返回可读原因（连接失败 / 上游状态码 / 非 OpenAI 格式）。
    ⚠️ 会向调用方给出的 URL 发请求——与模型配置本身的用途同域，且已挂 require_admin。
    """
    base_url = str(req.get("base_url") or "").strip()
    if not base_url:
        raise HTTPException(400, "缺少 Base URL")
    if not re.match(r"^https?://", base_url, re.I):
        raise HTTPException(400, "Base URL 必须以 http:// 或 https:// 开头")
    _assert_not_internal_url(base_url)  # P1-3: SSRF 防护
    # 2026-10-06 审查复核（SSRF：把库内 Key 发往调用方指定地址）：调用者=管理员
    # （require_admin + C-4 来源防线），管理员凭据在本产品语义下≈本机完全权限
    # （可直接读 .env/DB），此端未扩大实际能力面；且不跟随重定向（httpx 默认）、
    # 有超时。判定：接受（与 files.py 同名条目同属单机语义）；防的是低权 CSRF，
    # 已由 require_admin 的 Origin/Host 检查覆盖。
    api_key = await _resolve_api_key(req)
    url = _build_models_url(base_url)
    ids = await _fetch_openai_models(url, api_key)
    return {"models": ids, "count": len(ids)}


@router.post("/api/admin/models", dependencies=[Depends(require_admin)])
def admin_save_model(req: dict):
    """创建或更新模型配置。

    合并语义：请求中未出现的字段沿用现有值（避免部分更新清空 api_key 等敏感字段）；
    显式传空字符串 = 清空该字段；temperature 传空 = 恢复默认。
    """
    model_id = req.get("id", "")
    if not model_id:
        raise HTTPException(400, "缺少模型 ID")
    try:
        rows = query("SELECT * FROM model_configs WHERE id=?", (model_id,))
        base = dict(rows[0]) if rows else {}
    except Exception as e:
        # 2026-10-13（P1-14）：此前静默 `base = {}`，而下面的合并语义是「请求未出现
        # 的字段沿用现值」——读库失败（SQLite 锁超时）后一次**部分更新**就会把
        # api_key / base_url / persona 等未传字段全部写成 ""，模型配置被清空。
        # 读不到现值就无法安全合并：宁可 503 让用户重试。
        raise HTTPException(503, f"模型配置读取失败，已拒绝写入以免清空现有配置: {scrub_credentials(str(e))[:80]}")
    now = time.time()

    def val(key, default=""):
        if key in req:
            return req.get(key)
        return base.get(key, default)

    # 人设注入防护：persona 含底层模型名 → 拒绝（防止人设覆盖身份规则）
    _assert_persona_clean(str(req.get("persona") or ""))

    # 2026-11-29（RT-3 修复）：落库前的 base_url 必须与「拉取可用模型」探测路径
    # 走同一 SSRF 闸门。此前 _assert_not_internal_url 只挂在 admin_available_models，
    # 而真正被 LLM 调用消费的是这里写入的值——等于防护只拦了「先探测」，
    # 没拦「直接保存利用」。管理员面本就高权限，但既然写了闸门就不该留裸奔路径。
    _base_url_in = str(req.get("base_url") or "").strip()
    if _base_url_in and "base_url" in req:
        if not re.match(r"^https?://", _base_url_in, re.I):
            raise HTTPException(400, "Base URL 必须以 http:// 或 https:// 开头")
        try:
            _assert_not_internal_url(_base_url_in)
        except HTTPException:
            raise
        except Exception as e:
            # 解析失败（域名不存在等）不应阻断保存——留待首次调用时报错
            print(f"[admin] base_url 预检跳过（解析失败）: {scrub_credentials(str(e))[:80]}")

    # P0-2：传入脱敏值或显式占位符视为未修改，沿用库中原 Key
    api_key_in = str(req.get("api_key") or "")
    if "api_key" in req and (api_key_in == "__UNCHANGED__" or
                             ("***" in api_key_in and api_key_in != base.get("api_key", ""))):
        req = dict(req)
        req["api_key"] = base.get("api_key", "")

    # 2026-10-03：推理强度（关闭 ''/off、中 medium、Max max）；未传沿用现有、非法值落关闭
    # F4 修复：白名单以 settings.REASONING_EFFORT_LEVELS 为**唯一来源**——此前硬编码
    # 元组，将来加档位只改一处会让新档位被静默落成「关闭」（非法值兜底恰好掩盖）
    if "reasoning_effort" in req:
        _effort_in = str(req.get("reasoning_effort") or "").strip().lower()
        reasoning_effort = _effort_in if _effort_in in REASONING_EFFORT_LEVELS else ""
    else:
        reasoning_effort = base.get("reasoning_effort", "") or ""

    # P0-B：temperature 可调（空/无效 → NULL = 未设置，沿用默认；未传 → 沿用现有）
    if "temperature" in req:
        try:
            temp_val = req.get("temperature")
            temperature = float(temp_val) if temp_val not in (None, "") else None
        except (TypeError, ValueError):
            temperature = None
    else:
        temperature = base.get("temperature")

    # B2-2 修复：入队失败（写队列满）返回 503——此前静默返回 200「已保存」，
    # 前端假成功，配置实际丢弃
    # 2026-10-06 待办闭环（竞态根因）：模型配置是用户可见数据，紧随的
    # GET /api/admin/models 就查库——原 async_write 入队后台线程，读回有毫秒级
    # 竞态（测试偶发假失败同源）。项目约定：用户可见业务数据走 sync_write。
    if not sync_write(
        """INSERT OR REPLACE INTO model_configs
           (id, display_name, api_key, base_url, model_name, icon, color, specialty, persona, custom_prompt, capability, cost, temperature, reasoning_effort, is_enabled, sort_order, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT created_at FROM model_configs WHERE id=?),?),?)""",
        (model_id, val("display_name", model_id), val("api_key", ""),
         val("base_url", ""), val("model_name", ""),
         val("icon", "🤖"), val("color", "#888"), val("specialty", ""),
         val("persona", ""), val("custom_prompt", ""),
         val("capability", ""), val("cost", ""),
         temperature, reasoning_effort,
         val("is_enabled", 1), val("sort_order", 0),
         model_id, now, now)):
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    invalidate_identities_cache()
    return {"status": "saved", "id": model_id}


@router.delete("/api/admin/models/{model_id}", dependencies=[Depends(require_admin)])
def admin_delete_model(model_id: str):
    """删除模型配置"""
    # B2-2 补漏：入队失败返回 503，不假报"已删除"
    if not sync_write("DELETE FROM model_configs WHERE id=?", (model_id,)):  # 同①：可见数据同步写
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    # 2026-10-24 UI 实测：删除后 5 秒 TTL 内 /api/model-identities 仍返回已删
    # 模型（前端刷新后参与模型卡/新建会话弹窗仍显示它）。与保存/改人设同口径：
    # 写操作后显式失效身份缓存。
    invalidate_identities_cache()
    return {"status": "deleted"}


# ═══ N11：人设模板 + 场景预设 ═══
# 模板库是「可复用的人设正文」：平时挂在库里，套用时写进 model_configs.persona。
# 场景预设 = 同一 scene 下的一组模板批量套用到各自 model_hints 指定的模型。
PERSONA_TEMPLATE_NAME_MAX = 40
PERSONA_TEMPLATE_BODY_MAX = 2000


def _persona_hints(raw) -> list:
    """归一化 model_hints：接受数组或逗号串，只保留真实存在的 backend id。"""
    if isinstance(raw, str):
        items = re.split(r"[,，\s]+", raw)
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    try:
        known = {r["id"] for r in query("SELECT id FROM model_configs")}
    except Exception:
        known = set()
    out = []
    for it in items:
        s = str(it).strip()
        if s and s in known and s not in out:
            out.append(s)
    return out


@router.get("/api/admin/persona-templates", dependencies=[Depends(require_admin)])
def admin_list_persona_templates():
    """人设模板库 + 场景清单（场景由模板的 scene 字段去重而来）"""
    try:
        rows = query("SELECT * FROM persona_templates ORDER BY scene, name")
    except Exception as e:
        # 2026-10-06 复核：此前 except 吞掉返回空列表——DB 故障被伪装成
        # 「没有模板」，用户看到模板凭空消失。与同文件其余查询端点同口径 503。
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")
    templates, scenes = [], []
    for r in rows:
        t = dict(r)
        # 清单 1.4：解析失败记日志 + 保留原始串
        t["model_hints"] = parse_json_field(t.get("model_hints"), [],
                                            source="persona_templates.model_hints")
        templates.append(t)
        scene = (t.get("scene") or "").strip()
        if scene and scene not in scenes:
            scenes.append(scene)
    return {"templates": templates, "scenes": scenes}


@router.post("/api/admin/persona-templates", dependencies=[Depends(require_admin)])
def admin_save_persona_template(req: dict):
    """新建或更新人设模板（id 缺省 = 新建）。

    合并语义：请求中**未出现**的字段沿用现值（与 `/api/admin/models` 一致）——
    否则部分更新会把没说到的字段静默清空（比如只改正文却丢掉了适用模型）。
    显式传空值 = 清空该字段。

    正文过与 persona 同一道脱敏闸门（`_assert_persona_clean`）——模板最终会写进
    model_configs.persona，不共用闸门就等于开了一个绕过口。
    """
    tid = str(req.get("id") or "").strip()
    base = {}
    if tid:
        rows = query("SELECT * FROM persona_templates WHERE id=?", (tid,))
        if not rows:
            raise HTTPException(404, "模板不存在")
        base = dict(rows[0])
    else:
        tid = uuid.uuid4().hex[:12]

    def val(key, default=""):
        return req[key] if key in req else base.get(key, default)

    name = re.sub(r"\s+", " ", str(val("name") or "")).strip()[:PERSONA_TEMPLATE_NAME_MAX]
    body = str(val("body") or "").strip()[:PERSONA_TEMPLATE_BODY_MAX]
    if not name:
        raise HTTPException(400, "模板名称不能为空")
    if not body:
        raise HTTPException(400, "模板正文不能为空")
    _assert_persona_clean(body)
    scene = re.sub(r"\s+", " ", str(val("scene") or "")).strip()[:PERSONA_TEMPLATE_NAME_MAX]
    if "model_hints" in req:
        hints = _persona_hints(req.get("model_hints"))
    else:
        hints = parse_json_field(base.get("model_hints"), [],
                                 source="persona_templates.model_hints(合并)")
    now = time.time()
    # 模板是用户可见、需「写后立即可读」的业务数据（保存后列表要立刻刷新），走 sync_write
    if not sync_write(
        """INSERT OR REPLACE INTO persona_templates
           (id, name, body, ref_skill_id, model_hints, scene, created_at, updated_at)
           VALUES (?,?,?,COALESCE((SELECT ref_skill_id FROM persona_templates WHERE id=?),''),?,?,
                   COALESCE((SELECT created_at FROM persona_templates WHERE id=?),?),?)""",
        (tid, name, body, tid, json.dumps(hints, ensure_ascii=False), scene, tid, now, now)
    ):
        raise HTTPException(503, "模板存储暂不可用，请稍后重试")
    return {"status": "saved", "id": tid, "model_hints": hints}


@router.delete("/api/admin/persona-templates/{tid}", dependencies=[Depends(require_admin)])
def admin_delete_persona_template(tid: str):
    """删除人设模板（只删模板，不回滚已经套用到模型上的人设）"""
    if not sync_write("DELETE FROM persona_templates WHERE id=?", (tid,)):
        raise HTTPException(503, "模板存储暂不可用，请稍后重试")
    return {"status": "deleted", "id": tid}


@router.post("/api/admin/persona-templates/apply", dependencies=[Depends(require_admin)])
def admin_apply_persona_scene(req: dict):
    """场景预设套用：把某场景下的模板批量写入对应模型的 persona。

    - `model_hints` 为空 = 适用**全部启用模型**；否则只套到 hints 里的 backend。
    - `dry_run=true` 只回预览计划不落库（前端二次确认用）——套用会覆盖既有
      人设，属破坏性操作，必须让用户先看清将要改哪些模型。
    """
    scene = str(req.get("scene") or "").strip()
    dry = bool(req.get("dry_run"))
    if not scene:
        raise HTTPException(400, "缺少场景名")
    tpls = query("SELECT * FROM persona_templates WHERE scene=?", (scene,))
    if not tpls:
        raise HTTPException(404, f"场景「{scene}」下没有模板")
    models = {r["id"]: dict(r) for r in
              query("SELECT id, display_name, persona, is_enabled FROM model_configs")}
    enabled = [mid for mid, m in models.items() if m.get("is_enabled")]
    plan, applied, changed = [], [], False
    for t in tpls:
        hints = parse_json_field(t.get("model_hints"), [],
                                 source="persona_templates.model_hints(套用)")
        targets = [h for h in hints if h in models] if isinstance(hints, list) and hints else enabled
        for mid in targets:
            plan.append({
                "template_id": t["id"], "template": t["name"], "model": mid,
                "display_name": models[mid].get("display_name") or mid,
                "was": models[mid].get("persona") or "",
                "now": t["body"],
            })
    if not dry:
        for p in plan:
            if p["was"] == p["now"]:
                continue
            if not sync_write("UPDATE model_configs SET persona=?, updated_at=? WHERE id=?",
                              (p["now"], time.time(), p["model"])):
                raise HTTPException(503, "写入失败，部分模型可能已套用，请刷新后重试")
            changed = True
            applied.append(p)
        if changed:
            invalidate_identities_cache()   # 身份缓存 5s TTL：显式失效，避免后台看到旧人设
    return {"scene": scene, "dry_run": dry,
            "plan": plan, "count": len(plan), "applied_count": len(applied)}


@router.get("/api/admin/token-summary", dependencies=[Depends(require_admin)])
def admin_token_summary():
    """全局 Token 消耗总览（按模型汇总）

    2026-10-03：与排行同口径——主持人并入其底层模型（用户拍板），
    此前该表会直接显示一行 `moderator`。归并逻辑见 `_aggregate_tokens_by_model`。
    """
    from engine.identities import get_identities
    return {"summary": _aggregate_tokens_by_model(get_identities())}


def _brand_backend_map(identities: dict) -> dict:
    """brand 显示名 → 后端 id 映射（主持人归并共用）。

    2026-10-06 复核：会话明细与全局排行两处此前各持一份逐字相同的构造，
    提取防口径漂移。
    """
    m: dict = {}
    for bid, ident in identities.items():
        b = (ident or {}).get("brand")
        if b and b not in m:
            m[b] = bid
    return m


def _merge_key_for_row(d: dict, brand_to_backend: dict):
    """行归并键：moderator 行 → 其底层后端 id；无法归属返回 None；其余原样。"""
    agent = d["agent_name"]
    if agent != "moderator":
        return agent
    m = (d.get("model") or "").strip()
    if m in ("", "主持人", "裁判"):
        return None
    return brand_to_backend.get(m)


@router.get("/api/admin/sessions/{sid}/tokens", dependencies=[Depends(require_admin)])
def admin_session_tokens(sid: str):
    """单个会话的 Token 消耗明细

    2026-10-03 用户拍板：与排行/总览同口径——**主持人并入其底层模型**（「谁主持
    算谁」），此前会单列一行 `moderator`。归并方式直接把该会话的行替换掉
    agent_name 后聚合（复用同一 brand→backend 映射，口径一致）。
    """
    try:
        from engine.identities import get_identities
        identities = get_identities()
        brand_to_backend = _brand_backend_map(identities)
        rows = query("""
            SELECT agent_name, model,
                   SUM(input_tokens) as total_input,
                   SUM(output_tokens) as total_output,
                   COUNT(*) as call_count
            FROM token_usage
            WHERE session_id=?
            GROUP BY agent_name, model
        """, (sid,))
        merged: dict = {}
        for r in rows:
            d = dict(r)
            key = _merge_key_for_row(d, brand_to_backend)
            if key is None:
                continue      # 无法归属的历史行：与排行同口径，直接丢弃
            slot = merged.setdefault(key, {"agent_name": key, "model": d.get("model") or "",
                                           "total_input": 0, "total_output": 0, "call_count": 0})
            slot["total_input"] += d.get("total_input") or 0
            slot["total_output"] += d.get("total_output") or 0
            slot["call_count"] += d.get("call_count") or 0
        out = []
        for key, slot in merged.items():
            ident = identities.get(key)
            slot["display_name"] = ident["brand"] if ident else key
            out.append(slot)
        out.sort(key=lambda x: x["total_input"], reverse=True)
        return {"session_id": sid, "breakdown": out}
    except Exception as e:
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.get("/api/admin/strategy", dependencies=[Depends(require_admin)])
def admin_get_strategy():
    """P2-7：全局默认协作策略"""
    return {"strategy": get_global_strategy()}


@router.get("/api/admin/client-display", dependencies=[Depends(require_admin)])
def admin_get_client_display():
    """客户端显示选项（哪些模块显示在群聊客户端）"""
    return {"options": get_client_display_options()}


@router.put("/api/admin/client-display", dependencies=[Depends(require_admin)])
def admin_put_client_display(req: dict):
    """保存客户端显示选项（仅承认已知键，未知键忽略）"""
    opts = get_client_display_options()
    incoming = req.get("options") or {}
    for k in opts:
        if k in incoming:
            v = incoming[k]
            opts[k] = v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")
    if not async_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES ('client_display_options',?)",
                       (json.dumps(opts, ensure_ascii=False),)):
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    return {"options": opts}


@router.put("/api/admin/strategy", dependencies=[Depends(require_admin)])
def admin_put_strategy(req: dict):
    """P2-7：保存全局默认协作策略（幂等覆盖，非法值忽略）"""
    merged = dict(DEFAULT_STRATEGY)
    incoming = req.get("strategy") or {}
    for k in DEFAULT_STRATEGY:
        v = incoming.get(k)
        if v is None or v == "":
            # 2026-09-27 第六轮复审（P2-6）：显式 None = 清空（跟随/自动）——
            # 此前 continue 保留旧值，用户永远无法改回默认。消费端有兜底：
            # max_turns_per_agent None → 跟随 max_rounds；max_total_messages 0 → 自动
            if k in ("max_turns_per_agent", "max_total_messages") and k in incoming:
                merged[k] = None if k == "max_turns_per_agent" else 0
            continue
        try:
            merged[k] = int(v)
        except (TypeError, ValueError):
            continue
    if not sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES ('default_strategy',?)",
                      (json.dumps(merged, ensure_ascii=False),)):
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    return {"strategy": merged}


# ═══ P0-B：后台数据扩充（只读，全部挂鉴权）═══

def _aggregate_tokens_by_model(identities: dict) -> list:
    """按**模型**聚合 token_usage：**主持人并入其底层模型**（2026-10-03 用户拍板）。

    用户口径：「主持人选择谁就消耗谁的 token」——主持人的开销并入当时主持的那个
    模型那一行（`token_usage.model` 列存的正是该模型显示名，写入见
    `groupchat_run._monitor_tokens_and_health`）。此前（完整版审计#36）刻意把主持人
    单列成「主持人（某模型）」以便区分开销，现按用户要求取消单列。

    归并键：主持人行 → 其 model 显示名映射回后端 id；其余行 → agent_name 原样。
    历史行（model 列为「主持人/裁判/空」）无法归属 → **直接丢弃**（2026-10-03 用户拍板：
    与其单列一行「未标注底层模型」不如不显示；仅 3 条历史行、量级 238 tokens）。
    会话数：按 (agent_name, model, session_id) 三元组聚合后**用会话 id 去重集合**
    统计——直接相加各组 DISTINCT 会把同一会话里的主持人与成员各算一次。
    """
    brand_to_backend = _brand_backend_map(identities)
    rows = query("""
        SELECT agent_name, model, session_id,
               SUM(input_tokens) as total_input,
               SUM(output_tokens) as total_output
        FROM token_usage
        GROUP BY agent_name, model, session_id
    """)
    merged: dict = {}
    for r in rows:
        d = dict(r)
        key = _merge_key_for_row(d, brand_to_backend)  # 2026-10-06 复核：共用归并口径
        if key is None:
            continue      # 2026-10-03 用户拍板：无法归属的历史行直接丢弃（不再单列）
        slot = merged.setdefault(key, {"agent_name": key, "model": d.get("model") or "",
                                       "total_input": 0, "total_output": 0, "sessions": set()})
        slot["total_input"] += d.get("total_input") or 0
        slot["total_output"] += d.get("total_output") or 0
        slot["sessions"].add(d.get("session_id"))
    out = []
    for key, slot in merged.items():
        ident = identities.get(key)
        display = ident["brand"] if ident else key
        out.append({"agent_name": key, "display_name": display, "model": slot["model"],
                    "total_input": slot["total_input"], "total_output": slot["total_output"],
                    "session_count": len(slot["sessions"])})
    out.sort(key=lambda x: (x["total_input"] + x["total_output"]), reverse=True)
    return out


@router.get("/api/admin/model-token-rank", dependencies=[Depends(require_admin)])
def admin_model_token_rank():
    """模型 Token 消耗排行（按模型聚合，主持人并入其底层模型——见归并函数说明）"""
    try:
        from engine.identities import get_identities
        return {"rank": _aggregate_tokens_by_model(get_identities())}
    except Exception as e:
        # 清单 2.2：查询失败必须区别于「查无数据」——不再伪装成空列表
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.get("/api/admin/selections", dependencies=[Depends(require_admin)])
def admin_selections(limit: int = 50, session_id: str = None):
    """发言决策记录（可按会话筛选）"""
    try:
        if session_id:
            rows = query(
                """SELECT ss.*, s.name as session_name FROM speaker_selection ss
                   LEFT JOIN sessions s ON s.id=ss.session_id
                   WHERE ss.session_id=? ORDER BY ss.id DESC LIMIT ?""",
                (session_id, max(1, min(limit, 200))))
        else:
            rows = query(
                """SELECT ss.*, s.name as session_name FROM speaker_selection ss
                   LEFT JOIN sessions s ON s.id=ss.session_id
                   ORDER BY ss.id DESC LIMIT ?""",
                (max(1, min(limit, 200)),))
        return {"selections": [dict(r) for r in rows]}
    except Exception as e:
        # 清单 2.2：查询失败 ≠ 查无数据
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.get("/api/admin/safety-logs", dependencies=[Depends(require_admin)])
def admin_safety_logs(limit: int = 50):
    """安全拦截记录"""
    try:
        rows = query("SELECT * FROM safety_log ORDER BY id DESC LIMIT ?",
                     (max(1, min(limit, 200)),))
        return {"logs": [dict(r) for r in rows]}
    except Exception as e:
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.get("/api/admin/alerts-history", dependencies=[Depends(require_admin)])
def admin_alerts_history(limit: int = 50):
    """告警历史（alerts 表）"""
    try:
        rows = query("SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?",
                     (max(1, min(limit, 200)),))
        return {"alerts": [dict(r) for r in rows]}
    except Exception as e:
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.get("/api/admin/anomaly-logs", dependencies=[Depends(require_admin)])
def admin_anomaly_logs(limit: int = 50, session_id: str = "", severity: str = ""):
    """N12：异常明细（anomaly_log）—— 此前该表只有写入路径，没有任何读取接口。

    与 alerts 的分工：`alerts` 是**平台级**告警（有 code、有解决状态、critical 会外发），
    `anomaly_log` 是**会话级**逐条明细（空输出/超长输出/复读循环/上下文裁剪）。
    两者此前只有前者可见，异常明细在库里烂掉——这个接口就是它的出口。
    """
    cond, params = [], []
    if session_id:
        cond.append("session_id=?")
        params.append(session_id)
    if severity:
        cond.append("severity=?")
        params.append(severity)
    sql = "SELECT * FROM anomaly_log"
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    try:
        rows = query(sql, tuple(params))
        return {"anomalies": [dict(r) for r in rows], "count": len(rows)}
    except Exception as e:
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


@router.post("/api/admin/alerts/{alert_id}/resolve", dependencies=[Depends(require_admin)])
def admin_resolve_alert(alert_id: str):
    """手动复位单条告警（人工确认问题已处理）。

    「🔄 复检未解决」只按**模型名**匹配、自动解决模型恢复的告警；像
    `chat_thread_timeout` 这类标题里是会话 id 的，永远匹配不到 → 需要手动出口。
    """
    rows = query("SELECT id, is_resolved FROM alerts WHERE id=?", (alert_id,))
    if not rows:
        raise HTTPException(404, "告警不存在")
    if rows[0]["is_resolved"]:
        return {"status": "already_resolved", "id": alert_id}
    if not sync_write("UPDATE alerts SET is_resolved=1, resolved_at=? WHERE id=?",
                      (time.time(), alert_id)):
        raise HTTPException(503, "写入失败，请稍后重试")
    return {"status": "resolved", "id": alert_id}


@router.post("/api/admin/alerts-recheck", dependencies=[Depends(require_admin)])
async def admin_alerts_recheck():
    """复检未解决告警：对相关模型重新做连通性检测，恢复正常的自动标记为已解决"""
    from config.settings import load_model_configs

    def _run():
        resolved = []
        for c in load_model_configs():
            r = _probe_backend(c["id"])
            if r["ok"]:
                rows = query(
                    "SELECT id FROM alerts WHERE is_resolved=0 AND (title LIKE ? OR title LIKE ?)",
                    (f"%{c['display_name']}%", f"%{c['id']}%"))
                for row in rows:
                    # 2026-10-06 复核：此前忽略写入结果——入队失败仍计入「已解决」，
                    # 接口假报成功。仅入队成功才计入（与 resolve 端点口径一致）。
                    if async_write("UPDATE alerts SET is_resolved=1, resolved_at=? WHERE id=?",
                                   (time.time(), row["id"])):
                        resolved.append(c["display_name"])
        return resolved

    resolved = await asyncio.to_thread(_run)
    return {"resolved": resolved, "count": len(resolved)}


@router.get("/api/admin/llm-traces", dependencies=[Depends(require_admin)])
def admin_llm_traces(limit: int = 50):
    """LLM 调用链路（最近 N 条）"""
    try:
        rows = query(
            """SELECT t.*, s.name as session_name FROM llm_traces t
               LEFT JOIN sessions s ON s.id=t.session_id
               ORDER BY t.timestamp DESC LIMIT ?""",
            (max(1, min(limit, 200)),))
        return {"traces": [dict(r) for r in rows]}
    except Exception as e:
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


# ═══ API 连通性检测（后台「检测API」按钮）═══

def _probe_backend(backend: str) -> dict:
    """对单个模型做一次轻量真实调用（max_tokens 很小，超时 30s）"""
    import openai
    try:
        llm = get_llm_config(backend)
        cfg = llm["config_list"][0]
        # 2026-10-13（P1-20）：此前每次探测新建 client 且从不关闭（OpenAI SDK 内部
        # 持有 httpx 连接池）——反复点「检测API」会持续泄漏 socket/连接对象。
        # 用 with 保证释放（与 chat_engine.Planner.decompose 的 finally close 同口径）。
        t0 = time.time()
        with openai.OpenAI(
                api_key=cfg.get("api_key"),
                base_url=str(cfg.get("base_url")) if cfg.get("base_url") else None,
                timeout=__import__("httpx").Timeout(connect=10.0, read=20.0,
                                                    write=10.0, pool=10.0)) as client:
            r = client.chat.completions.create(
                model=cfg.get("model"),
                messages=[{"role": "user", "content": "只回复两个字符：OK"}],
                max_tokens=8)
        text = r.choices[0].message.content if r.choices else "OK"
        return {"backend": backend, "ok": True, "latency_ms": round((time.time() - t0) * 1000),
                "reply": (text or "OK")[:20]}
    except ValueError:
        return {"backend": backend, "ok": False, "latency_ms": 0,
                "error": "未配置 API Key", "code": "LLM_401_AUTH"}
    except Exception as e:
        return {"backend": backend, "ok": False, "latency_ms": 0,
                "error": str(e)[:150], "code": classify_llm_error(e)}


@router.post("/api/admin/check-apis", dependencies=[Depends(require_admin)])
async def admin_check_apis():
    """检测所有启用模型的 API 连通性；失败的写入告警历史（带告警代码）"""
    from config.settings import load_model_configs

    def _run():
        results = []
        for c in load_model_configs():
            r = _probe_backend(c["id"])
            r["brand"] = c["display_name"]
            results.append(r)
            if not r["ok"]:
                try:
                    from monitor.alert_manager import AlertManager
                    from redact import scrub_credentials  # C-5：上游错误落库前脱敏
                    AlertManager().alert(
                        alert_type="api_check_failure",
                        level="warning",
                        title=f"{c['display_name']} API 检测失败",
                        detail=(f"[{r['code']}] {c['display_name']} 连通性检测失败："
                                f"{scrub_credentials(str(r['error']))[:300]}"),
                        source="api_check",
                        code=r["code"])
                except Exception:
                    pass
        return results

    results = await asyncio.to_thread(_run)
    ok_n = sum(1 for r in results if r["ok"])
    return {"total": len(results), "ok": ok_n, "failed": len(results) - ok_n, "results": results}


# ═══ P0-B：主持人提示词自定义（自由讨论模式）═══
# 2026-10-06 复核：MODERATOR_PROMPT_KEY / get_moderator_prompt_override 本文件
# 曾再定义一份（与顶部 `from engine.grouprun import ...` 同名——本地定义把导入
# 覆盖掉）。已删除本地副本，统一用 grouprun 权威实现（否则键名/逻辑在两边
# 漂移时，PUT 写一处、grouprun 读另一处，覆盖静默失效）。


@router.get("/api/admin/moderator-prompt", dependencies=[Depends(require_admin)])
def admin_get_moderator_prompt():
    return {"override": get_moderator_prompt_override(), "default": MODERATOR_PROMPT}


@router.put("/api/admin/moderator-prompt", dependencies=[Depends(require_admin)])
def admin_put_moderator_prompt(req: dict):
    override = (req.get("override") or "").strip()
    if not sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                      (MODERATOR_PROMPT_KEY, override)):
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    return {"override": override}


# ═══ 提示词方案 P1：调派成员提示词自定义（仅任务调派模式生效）═══

@router.get("/api/admin/dispatch-agent-prompt", dependencies=[Depends(require_admin)])
def admin_get_dispatch_agent_prompt():
    return {"override": get_dispatch_agent_prompt_override(), "default": DISPATCH_AGENT_PROMPT}


@router.put("/api/admin/dispatch-agent-prompt", dependencies=[Depends(require_admin)])
def admin_put_dispatch_agent_prompt(req: dict):
    override = (req.get("override") or "").strip()
    if not sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                      (DISPATCH_AGENT_PROMPT_KEY, override)):
        raise HTTPException(503, "配置存储暂不可用，请稍后重试")
    return {"override": override}


@router.get("/api/admin/sessions", dependencies=[Depends(require_admin)])
def admin_list_sessions():
    """管理员查看所有会话（含 token 统计）"""
    rows = query("""
        SELECT s.id, s.name, s.backend, s.created_at, s.status, s.total_rounds,
               (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) as msg_count,
               (SELECT COALESCE(SUM(input_tokens+output_tokens),0) FROM token_usage t WHERE t.session_id=s.id) as total_tokens
        FROM sessions s
        WHERE s.id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'
        ORDER BY s.created_at DESC
        LIMIT 100
    """)
    result = []
    for r in rows:
        result.append({
            "id": r["id"], "name": r["name"], "backend": r["backend"],
            "created_at": r["created_at"],
            # 软删除：客户端删除的会话保留 deleted 状态，后台可见可复盘（数据已保留）
            "status": r["status"],
            "total_rounds": r["total_rounds"],
            "msg_count": r["msg_count"],
            "total_tokens": r["total_tokens"],
        })
    seen = {r["id"] for r in result}
    # 2026-10-06 待办闭环：遍历 active_sessions 先取锁内快照——会话可被并发
    # 创建/删除，直接迭代遇字典变更会 RuntimeError 500（与 chat.list_sessions 同款）
    with state_lock:
        _active_snapshot = list(active_sessions.items())
    for sid, mon in _active_snapshot:
        if sid not in seen:
            with state_lock:  # M1：快照遍历
                msgs = list(session_messages.get(sid, []))
            total_tok = sum(e.get("tokens", 0) for e in msgs)
            result.insert(0, {
                "id": sid, "name": mon.name, "backend": mon.backend,
                "created_at": getattr(mon, '_started', 0),
                # P5：active 会话的轮次按内存消息现算，不再硬编码 0
                "status": "active",
                "total_rounds": max((e.get("round", 0) or 0) for e in msgs) if msgs else 0,
                "msg_count": len(msgs), "total_tokens": total_tok,
            })
    return {"sessions": result}


# ═══ N3：诊断包导出 ═══

@router.get("/api/admin/diagnostics/export", dependencies=[Depends(require_admin)])
async def export_diagnostics(request: Request):
    """一键下载诊断包：logs + DB 一致性快照 + 脱敏配置。

    P2-8：增加导出频率限制（1 次/小时/IP）。
    """
    ip = (request.client.host if request.client else "") or "unknown"
    _throttle_diag_export(ip)
    try:
        data, stem = await asyncio.to_thread(build_diagnostics_package)
    except Exception as e:
        raise HTTPException(503, f"诊断包生成失败: {scrub_credentials(str(e))[:150]}") from e
    return Response(
        content=data, media_type="application/zip",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(stem + '.zip')}"})
