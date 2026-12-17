"""
协作策略默认值与全局设置（审计修复#23：从 server.py 拆出）
"""
import json

from monitor.db import query

DEFAULT_STRATEGY = {
    "moderator_interval": 3,
    "moderator_max": 5,
    "max_turns_per_agent": None,   # None → 跟随本次 max_rounds
    "max_total_messages": 0,       # 0 → 自动（模型数×轮数×2，下限20）
    "max_rounds": 60,
    "summary_chars": 1500,
    "history_messages": 60,
}


def get_global_strategy() -> dict:
    """全局默认策略：DEFAULT_STRATEGY + global_settings 表覆盖"""
    st = dict(DEFAULT_STRATEGY)
    try:
        rows = query("SELECT value FROM global_settings WHERE key='default_strategy'")
        if rows and rows[0]["value"]:
            st.update(json.loads(rows[0]["value"]))
    except Exception:
        pass
    return st


# 客户端显示选项：管理员在后台勾选哪些模块显示在群聊客户端
CLIENT_DISPLAY_OPTIONS = {
    "当前消耗": False,   # ⏱ 当前消耗卡（Token/消息数）
    "协作策略": False,   # ⚙️ 协作策略卡（轮数/介入等参数）
    "参与模型": True,    # 🤖 参与模型卡（模型开关与主持人选择）
    "发言决策": False,   # 🎯 发言决策卡（有记录时才展示）
    "告警": False,       # 🚨 告警卡（有告警时才展示）
    "任务看板": True,    # 🗂 任务看板卡（任务调派模式且有任务时展示）
    # N23 改版：讨论结束后自动识别「待办」并由主持人补一条带导出按钮的消息。
    # 关掉 = 完全不跑那次抽取（也省一次 LLM 调用），讨论里不会出现任何相关消息。
    # ⚠️ 默认 **False**：本表里唯一的行为开关（其余都是纯显隐、零成本）——
    # 开着等于**每场讨论结束都自动多跑一次 LLM**，要就后台勾。
    "待办生成": False,
    # 批次六（清单 §7.3 第二个开关）：前端 Skill 上传入口。
    # 关（默认）：终端用户看不到上传按钮，只能用后台预置的 Skill；
    # 开：前端出现上传入口（后端闸门在 routers/skills.py:_public_upload_enabled）。
    "Skill 上传": False,
    # 2026-10-02 用户反馈：「分歧」在全员结论一致时默认写「无」——本开关开启后，
    # 主持人总结要挖掘各模型的侧重点差异并区分「事实分歧 / 视角侧重点差异」。
    # 行为开关（只改总结提示词，不额外调用 LLM），默认 **False**。
    "视角差异分歧": False,
    # 用户指定新增：客户端功能显隐（后台可关，前端入口随之消失）
    "导出": True,          # 工具栏「⬇ 导出」（N2 单会话导出）
    # 知识库相关（后台「🖥 客户端显示选项」卡内承载）
    "知识库入口": True,     # 顶栏「📚 知识库」页面入口
    "知识库上下文": True,   # 输入框「📚」按知识库总结发起讨论（N24）
    "知识库导出": True,     # /kb 页的导出按钮
}


def get_client_display_options() -> dict:
    """客户端显示选项：CLIENT_DISPLAY_OPTIONS + global_settings 表覆盖（仅承认已知键）"""
    opts = dict(CLIENT_DISPLAY_OPTIONS)
    try:
        rows = query("SELECT value FROM global_settings WHERE key='client_display_options'")
        if rows and rows[0]["value"]:
            saved = json.loads(rows[0]["value"])
            for k in opts:
                if k in saved:
                    opts[k] = bool(saved[k])
    except Exception:
        pass
    return opts
