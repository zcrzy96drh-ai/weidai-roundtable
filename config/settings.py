"""
多模型后端配置管理 — 支持 DB 动态加载 + .env 回退
管理员可在后台自定义模型名称、图标、API Key
"""
import logging  # P1-2（2026-12-17）：get_reasoning_effort/get_llm_config 的 DB
# 异常分支此前抛 NameError，用户可见的「回退 .env」语义失效（发布门禁审核 P1-2）。
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# 历史遗留：早期固定 7 家品牌后端；现已通用化，模型全部从 DB 动态加载，
# 或经 .env 通用 OpenAI 兼容键接入。此列表保留为空，仅作兼容占位。
ALL_BACKENDS: list[str] = []


# ═══ 动态模型配置（从 DB 加载，支持管理员自定义名称）═══

def load_model_configs() -> list[dict]:
    """从数据库加载所有启用的模型配置"""
    from monitor.db import query
    # 2026-10-03 修复：补次级排序键 id——`sort_order` 允许并列，而 SQLite 对并列
    # 只按 rowid 返回、**不是稳定契约**；且 admin 保存走 INSERT OR REPLACE（删+插）
    # 会给行分配新 rowid → 并列顺序会翻。该顺序被「前端主持人兜底（active[0]）」
    # 「身份表顺序」直接消费，漂移会导致主持人默认值随保存动作变化。
    rows = query(
        "SELECT * FROM model_configs WHERE is_enabled=1 ORDER BY sort_order, id")
    return [dict(r) for r in rows]


def get_model_identity(backend: str) -> dict:
    """返回模型的显示身份（优先使用管理员自定义名称）"""
    from monitor.db import query
    rows = query("SELECT * FROM model_configs WHERE id=?", (backend,))
    if rows:
        r = dict(rows[0])
        # 2026-10-13（P1-29）：此前 display_name/icon/color 用直接下标、specialty 用
        # .get——旧库缺列即 KeyError，整个身份表构建失败（前端一个模型都不显示）。
        return {
            "brand": r.get("display_name") or backend,
            "icon": r.get("icon") or "🤖",
            "color": r.get("color") or "#6B7280",
            "specialty": r.get("specialty", ""),
            "backend": r.get("id") or backend,
        }
    # 回退：通用默认身份（icon 默认 🤖、color 中性灰 #6B7280，不绑定品牌）
    # 2026-10-06 复核：补 "backend" 键——主分支有该键、回退分支缺，消费方
    # 直接 ident["backend"] 会在模型不存在时 KeyError（形状不一致）。
    return {"brand": backend, "icon": "🤖", "color": "#6B7280",
            "specialty": "", "backend": backend}


def _default_temperature(backend: str) -> float:
    """未在后台显式配置时的默认温度。
    P1 修复：默认 0.7，避免 temperature=0 导致输出过于确定性。"""
    return 0.7


def _parse_temperature(value, backend: str) -> float:
    """P1 修复：空字符串 / None 视为未设置，非法值也回退默认值，避免 float('') 抛异常。"""
    if value is None or str(value).strip() == "":
        return _default_temperature(backend)
    try:
        return float(value)
    except (TypeError, ValueError):
        return _default_temperature(backend)


# 2026-10-03 用户需求：推理强度三档（显示名：关闭 / 中 / Max）
# 落库值 → OpenAI 标准参数 reasoning_effort 的线上值；off/空 = 不发送该字段。
REASONING_EFFORT_LEVELS = {"off": None, "medium": "medium", "max": "high"}


def get_reasoning_effort(backend: str):
    """读该模型的推理强度档位，返回**将要发送的 reasoning_effort 值**（None=不发送）。

    为什么单独一个函数、而不是塞进 get_llm_config 的返回值：autogen 0.9 的
    `_LLMConfig` 是 extra_forbidden 的 pydantic 模型——顶层与 config_list 项内
    加自定义键都会 ValidationError（实测）。故该值由调用方挂到 agent 对象上，
    由流式路径（chat_engine.make_streaming_reply）读取。
    """
    try:
        from monitor.db import query
        rows = query("SELECT reasoning_effort FROM model_configs WHERE id=?", (backend,))
        if rows:
            return REASONING_EFFORT_LEVELS.get(str(rows[0]["reasoning_effort"] or "").strip().lower())
    except Exception as e:
        _logw = logging.getLogger("settings")
        _logw.warning("推理强度读取失败（%s）: %s", backend, str(e)[:100])
    return None


def resolve_temperature(value, backend: str) -> float:
    """**外部调用方设置温度的统一入口**（如会话命名器的固定 0.3）。

    2026-10-03 复查发现：命名器此前直接 `llm["temperature"] = 0.3` 改磁盘字典，
    绕过了温度解析——凡"绕过 get_llm_config 自己设温度"的调用点都必须走这里，
    与 DB 配置同源（含非法值回退）。
    """
    return _parse_temperature(value, backend)


def get_llm_config(backend: str = None) -> dict:
    """返回 AutoGen 标准的 config_list，优先从 DB 读取 API Key 与 temperature。

    backend 为模型配置 id（model_configs.id）。DB 是主路径（管理员后台动态增删）；
    未命中 DB 时回退到 .env 的通用 OpenAI 兼容键（OPENAI_API_KEY / OPENAI_BASE_URL /
    OPENAI_MODEL）。
    """
    backend = backend or os.getenv("DEFAULT_BACKEND", "")

    # 尝试从 DB 读取
    try:
        from monitor.db import query
        rows = query("SELECT * FROM model_configs WHERE id=? AND is_enabled=1", (backend,))
        if rows:
            r = dict(rows[0])
            cfg = {
                "model": r.get("model_name") or "",
                "api_key": r.get("api_key") or "",
                "base_url": r.get("base_url") or "",
            }
            if cfg["api_key"]:
                # P0-B：管理员显式配置 temperature 时优先，否则沿用默认
                # P1 修复：空字符串与非法值也回退默认值，避免 float("") 崩溃
                temperature = _parse_temperature(r.get("temperature"), backend)
                # 注：ag2 的 _LLMConfig 不接受 config_list 项里的 timeout 字段（超时在流式路径的
                # openai SDK 调用中控制，见 chat_engine.STREAM_TIMEOUT）
                return {"config_list": [cfg], "temperature": temperature}
    except Exception as e:
        _logw = logging.getLogger("settings")
        # P1-2 修复：记录完整堆栈信息以便排查配置漂移
        import traceback
        _logw.warning(
            "模型配置 DB 读取失败，回退 .env（%s）: %s\n%s",
            backend, str(e)[:120], traceback.format_exc()
        )

    # 通用 OpenAI 兼容回退（.env）
    cfg = {
        "model": os.getenv("OPENAI_MODEL", ""),
        "api_key": os.getenv("OPENAI_API_KEY", ""),
        "base_url": os.getenv("OPENAI_BASE_URL", ""),
    }
    if not cfg["api_key"]:
        raise ValueError("API Key 未配置：请在管理后台「模型管理」添加模型，或在 .env 设置 OPENAI_API_KEY")

    temperature = _default_temperature(backend)
    # 注：超时在流式路径的 openai SDK 调用中控制（chat_engine.STREAM_TIMEOUT），
    # ag2 的 _LLMConfig 不接受 config_list 项里的 timeout 字段

    return {"config_list": [cfg], "temperature": temperature}
