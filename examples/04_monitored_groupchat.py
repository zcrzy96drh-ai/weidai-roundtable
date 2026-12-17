"""
⚠️ 安全警告：本脚本仅供开发调试使用，会在本地执行模型生成的代码，无沙箱与资源限制。
请勿在生产环境或不受信任的输入上运行。

示例 4：全链路监控 + AgentPrune 的群聊协作
展示监控系统所有能力
"""
from pathlib import Path
import sys, os, json, time
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autogen import AssistantAgent, UserProxyAgent, GroupChat, GroupChatManager
from config.settings import get_llm_config
from agent_prune import AgentPruner
from monitor import MonitoredSession
from autogen_adapter import get_oai_messages_flat  # 2026-10-06 复核：版本敏感访问走适配层


def main():
    # 初始化监控会话（自动创建数据库、启动后台写入线程）
    mon = MonitoredSession(
        name="综合任务示例",
        backend="your-model-id",
    )

    print(f"📊 会话 ID: {mon.session_id}")
    print(f"📊 Dashboard: http://127.0.0.1:8899  (启动后访问)")
    print(f"{'='*60}")

    llm_config = get_llm_config("your-model-id")

    # ===== 创建 Agent（带监控包装） =====
    planner = mon.wrap_assistant(
        "planner",
        system_message="你是项目规划师。把任务分解为清晰的步骤并按顺序分配。",
        llm_config=llm_config,
    )
    coder = mon.wrap_assistant(
        "coder",
        system_message="你是高级 Python 工程师。编写简洁、可运行的代码。",
        llm_config=llm_config,
    )
    reviewer = mon.wrap_assistant(
        "reviewer",
        system_message="你是代码审查专家。检查代码质量、安全和性能。",
        llm_config=llm_config,
    )
    user = mon.wrap_user_proxy("user")

    # ===== AgentPrune: 检查上下文长度，超出时自动裁剪 =====
    pruner = AgentPruner(strategy="token_budget", max_tokens=8192)

    # ===== 群聊 =====
    groupchat = GroupChat(
        agents=[user, planner, coder, reviewer],
        messages=[],
        max_round=10,
        speaker_selection_method="auto",
    )
    manager = GroupChatManager(name="manager", groupchat=groupchat, llm_config=llm_config)

    # ===== 记录每条消息到监控 =====
    # P1 修复：为每个 agent 生成闭包，确保在 hook 签名单参时也能拿到目标 agent；
    # 并对 msg 类型做防御性处理（process_last_received_message 钩子传入的可能是 str 或 dict）。
    def make_hook(agent):
        def before_send(msg, recipient=None, silent=None):
            target = recipient if recipient is not None else agent

            # 防御：只处理 str/dict，其他类型直接透传
            if isinstance(msg, dict):
                content = str(msg.get('content', ''))
                sender_name = str(msg.get('name', '')) or getattr(target, 'name', '?')
            elif isinstance(msg, str):
                content = msg
                sender_name = getattr(target, 'name', '?')
            else:
                return msg

            # 上下文裁剪检查
            # 2026-10-06 复核：① 展平走 autogen_adapter.get_oai_messages_flat——
            # 原手工翻 _oai_messages 绕过适配层（升级 ag2 0.4+ 即碎）；
            # ② 单次 prune() 调用——prune 内部已含 needs_prune 判定，原
            # needs_prune+prune 对全上下文各扫一遍（长会话 O(n²) 重复计算）。
            # 注意：示例只演示裁剪核算；生产链路的「裁剪后自动应用」见
            # chat_engine.install_context_pruner（本示例不写回 _oai_messages）。
            flat = get_oai_messages_flat(target)
            _, meta = pruner.prune(flat)
            if meta.get("pruned"):
                print(f"  ✂️ AgentPrune: 裁剪 {meta.get('removed',0)} 条消息，"
                      f"节省 {meta.get('tokens_saved',0)} tokens "
                      f"(使用率 {meta.get('usage_before',0)*100:.0f}% → {meta.get('usage_after',0)*100:.0f}%)")

            # 记录到监控
            mon.record_message(sender_name, "assistant", content)

            # 模拟 LLM 调用记录（实际应在 receive 回调中获取真实数据）
            tok_est = len(content) // 3
            mon.record_llm_call(
                agent_name=sender_name,
                prompt_length=tok_est,
                latency_ms=500 + (hash(content) % 2000),
                input_tokens=tok_est,
                output_tokens=tok_est // 2,
                model=llm_config["config_list"][0]["model"],
            )
            return msg
        return before_send

    for agent in [planner, coder, reviewer]:
        agent.register_hook("process_last_received_message", make_hook(agent))

    print("🚀 启动群聊...")
    mon.new_round()

    result = user.initiate_chat(
        manager,
        message=(
            "我需要一个 Python 工具包 `text_tools.py`，包含：\n"
            "1. `word_frequency(text)` → dict，统计词频（忽略停用词）\n"
            "2. `extract_urls(text)` → list，提取所有 URL\n"
            "3. `is_chinese(text)` → bool，判断是否主要为中文\n\n"
            "请 planner 分解任务，coder 实现，reviewer 审查。"
        ),
    )

    # ===== 输出监控摘要 =====
    print(f"\n{'='*60}")
    print("📊 会话监控摘要")
    print(f"{'='*60}")

    summary = mon.summary()
    print(f"  会话: {summary['name']}")
    print(f"  耗时: {summary['duration_seconds']}s")
    print(f"  轮次: {summary['total_rounds']}")
    print(f"  消息数: {summary['total_messages']}")

    cost = summary['cost']
    print(f"\n  💰 费用:")
    print(f"    输入 Token: {cost['total_input_tokens']:,}")
    print(f"    输出 Token: {cost['total_output_tokens']:,}")
    # 注意：当前 cost_rmb 为占位 0，真实费用需要接入各模型单价表后计算
    print(f"    总费用: ¥{cost['total_cost_rmb']:.4f}  （当前为占位值）")

    sd = summary['silence_dominance']
    if sd['dominant']:
        print(f"  🔊 霸屏 Agent: {sd['dominant']}")
    if sd['silent']:
        print(f"  🔇 沉默 Agent: {sd['silent']}")

    if summary['anomalies']['total'] > 0:
        print(f"\n  ⚠️ 异常: {summary['anomalies']['total']} 个")
        for b in summary['anomalies']['breakdown']:
            print(f"    - {b['anomaly_type']} ({b['severity']}): {b['cnt']} 次")

    if summary['topic_tracking']['loop_detected']:
        print(f"  🔁 检测到对话循环!")

    alerts = summary['active_alerts']
    if alerts:
        print(f"\n  🚨 活跃告警: {len(alerts)} 个")
        for a in alerts[:5]:
            print(f"    [{a['level']}] {a['title']}")

    print(f"\n  📋 审计日志: 已自动记录")
    print(f"  🔄 会话回放: GET /api/sessions/{mon.session_id}/replay")

    # 导出完整回放 JSON
    replay_path = str(Path(__file__).resolve().parent.parent / f"replay_{mon.session_id}.json")
    with open(replay_path, "w", encoding="utf-8") as f:
        from monitor.session_replay import SessionReplay
        f.write(SessionReplay(mon.session_id).export_json())
    print(f"  💾 回放已导出: {replay_path}")

    mon.close()


if __name__ == "__main__":
    main()
