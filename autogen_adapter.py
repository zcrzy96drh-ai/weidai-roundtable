"""
AutoGen 版本适配层（审计修复#26）

集中所有 ag2/pyautogen 版本敏感接口，升级 0.4+（事件驱动、无 _oai_messages）时
只需改本文件。启动时调用 detect_version() 打印兼容性警告。
"""
import warnings


def detect_version() -> str:
    """返回 autogen 版本字符串；**能力检测**不兼容时才打印警告。

    早期版本按 (major, minor) >= (0, 4) 判断——但 ag2 0.9.x 仍完整保留 0.2.x API
    （register_reply / register_hook / _oai_messages / GroupChat(max_round=) 全部实测可用，
    见 requirements 锁定 pyautogen==0.9.0）。版本号推断不可靠，改为鸭子类型能力检测：
    缺少关键接口才告警，避免每次启动的虚假警报（审计修复）。
    """
    try:
        import autogen
        v = str(getattr(autogen, "__version__", "0.0.0"))
    except Exception:
        v = "unknown"
    missing = []
    try:
        from autogen import ConversableAgent as _CA
        # 注意：_oai_messages 是 __init__ 设置的实例属性，类上探测会误报——必须实例化
        probe = _CA("__cap_probe__", llm_config=False)
        for attr in ("register_reply", "register_hook", "_oai_messages"):
            if not hasattr(probe, attr):
                missing.append(attr)
    except Exception:
        missing.append("ConversableAgent")
    if missing:
        warnings.warn(
            f"[autogen_adapter] 当前 autogen {v} 缺少本平台依赖的接口: {missing}——"
            "群聊/流式/裁剪可能静默失效，请按本适配层头部注释迁移。")
    print(f"[server] autogen 版本探测: {v}（能力检测 {'通过' if not missing else '不兼容: ' + str(missing)}）")
    return v


def extract_last_oai_reply(agent) -> str:
    """从 agent._oai_messages 提取最后一条回复文本（总结提取用）。

    0.2.x：_oai_messages = {recipient_name: [msg_dict, ...]}
    0.4+：无此属性 → 返回 ""（调用方自行降级）
    """
    try:
        msgs_map = getattr(agent, "_oai_messages", None)
        if not msgs_map:
            return ""
        last_msgs = list(msgs_map.values())[-1] if msgs_map else []
        if not last_msgs:
            return ""
        m = last_msgs[-1]
        return m.get("content", "") if isinstance(m, dict) else str(m)
    except Exception as e:
        # 别静默吞：返回空串会让调用方「降级」得不留痕迹，排查时无从下手
        # （本平台两次踩过同类坑，见 docs/进度汇报-2026-09-30/项目进度汇报-技术版.md 附录 A）
        print(f"[autogen_adapter] extract_last_oai_reply 异常（降级为空串）: {str(e)[:120]}")
        return ""


_flat_warned = False


def get_oai_messages_flat(agent) -> list:
    """把 agent._oai_messages 展平为单一消息列表（裁剪/估算用）。

    0.4+ 无此属性 → 返回 []。
    """
    global _flat_warned
    try:
        msgs_map = getattr(agent, "_oai_messages", None)
        if not msgs_map:
            return []
        flat = []
        for group in msgs_map.values():
            flat.extend(group if isinstance(group, list) else [group])
        return flat
    except Exception as e:
        # 本函数挂在 process_all_messages_before_reply 钩子上——**每条消息前都会跑**，
        # 故只告警一次免得刷屏；但仍必须留痕，静默降级正是本平台踩过的坑。
        if not _flat_warned:
            _flat_warned = True
            print(f"[autogen_adapter] get_oai_messages_flat 异常（上下文裁剪降级为空列表，"
                  f"后续同类不再重复告警）: {str(e)[:120]}")
        return []


def register_streaming_reply(agent, reply_func) -> bool:
    """position=0 注册流式回复（0.2.x register_reply）。

    0.4+ 对应接口为 register_model_client / on_messages 事件，迁移时改此处。
    """
    try:
        from autogen import ConversableAgent as _CA
        agent.register_reply([_CA, None], reply_func, position=0)
        return True
    except Exception as e:
        print(f"[autogen_adapter] register_reply 失败（框架升级？流式回退原生路径）: {str(e)[:120]}")
        return False


def register_prune_hook(agent, hook) -> bool:
    """注册上下文裁剪 hook（process_all_messages_before_reply 为版本敏感钩子名）。

    0.4+ 无 register_hook 钩子体系，迁移时改此处（如 on_messages 拦截）。
    """
    try:
        agent.register_hook("process_all_messages_before_reply", hook)
        return True
    except Exception as e:
        print(f"[autogen_adapter] register_hook 失败（框架升级？上下文裁剪失效）: {str(e)[:120]}")
        return False
