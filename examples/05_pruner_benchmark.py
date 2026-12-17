"""
⚠️ 安全警告：本脚本仅供开发调试使用，会在本地执行模型生成的代码，无沙箱与资源限制。
请勿在生产环境或不受信任的输入上运行。

示例 5：AgentPrune 上下文裁剪策略对比
演示 4 种裁剪策略在相同输入下的表现
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_prune import AgentPruner, STRATEGY_REGISTRY, estimate_tokens


def generate_fake_messages(n: int = 50) -> list[dict]:
    """生成模拟消息"""
    import random
    templates = [
        "我写了一个函数来处理 {} 的逻辑",
        "发现一个 bug，在 {} 行需要修复",
        "代码审查通过，{} 部分没问题",
        "我认为 {} 的实现方案是最优的",
        "让我们讨论一下 {} 的设计模式",
        "OK，已完成 {} 的修改",
        "```python\ndef {}(x):\n    return x * 2\n```",
        "这里有个关键问题要注意: {} 需要额外处理边界情况",
        "还有一件事，{} 的性能需要优化",
        "好，我们结束这个任务的讨论",
    ]
    topics = ["数据库连接", "缓存层", "API 接口", "认证模块", "前端渲染",
              "消息队列", "日志系统", "配置管理", "错误处理", "测试用例"]
    return [
        {
            "role": "assistant",
            "name": f"agent_{i % 3}",
            "content": random.choice(templates).format(random.choice(topics))
        }
        for i in range(n)
    ]


def main():
    system_prompt = "你是一个AI助手。" * 50  # ~400 chars system prompt
    messages = generate_fake_messages(50)
    original_tokens = estimate_tokens(system_prompt) + sum(
        estimate_tokens(str(m["content"])) for m in messages
    )
    max_tokens = 4000

    print(f"原始消息: {len(messages)} 条, 预估 {original_tokens} tokens")
    print(f"模型上限: {max_tokens} tokens")
    print(f"使用率: {original_tokens/max_tokens*100:.0f}%")
    print(f"\n{'='*70}")

    strategies = ["sliding_window", "token_budget", "semantic_summary", "importance_weighted"]

    for name in strategies:
        # 强制触发裁剪 (warn_at_ratio=0 确保总是裁剪)
        pruner = AgentPruner(strategy=name, max_tokens=max_tokens, warn_at_ratio=0)
        pruned, meta = pruner.prune(messages, system_prompt)
        saved = meta.get("tokens_saved", 0)
        saved_pct = saved / max(original_tokens, 1) * 100
        usage_after = meta.get("usage_after", meta.get("usage", 0))

        # P1 修复：当 usage_after > 1 时防止负数宽度
        bar_width = max(0, int((1 - usage_after) * 40))
        bar = "█" * bar_width + "░" * (40 - bar_width)

        print(f"\n📌 {name}")
        print(f"   消息: {meta.get('messages_before', len(messages))} → "
              f"{meta.get('messages_after', len(pruned))} "
              f"(-{meta.get('removed', 0)}条)")
        print(f"   Token: {saved_pct:.0f}% 节省 ({saved} tokens)")
        print(f"   使用率: {meta.get('usage_before', 0)*100:.0f}% → {usage_after*100:.0f}%")
        print(f"   余量: [{bar}] {usage_after*100:.0f}%")

    # 演示 AutoPruningMixin 用法
    print(f"\n{'='*70}")
    print("🔄 模拟自动裁剪: 逐条添加消息直到触发裁剪")
    print(f"{'='*70}")

    # 用更小的预算制造裁剪触发场景
    auto_pruner = AgentPruner(strategy="token_budget", max_tokens=300,
                              warn_at_ratio=0.5, auto_prune=True)
    buffer = []
    for i, msg in enumerate(messages):
        buffer.append(msg)
        pruned_buf, meta = auto_pruner.prune(buffer, system_prompt)
        if meta.get("pruned"):
            print(f"  ✂️ 第 {i+1} 条消息后触发裁剪: "
                  f"{meta['messages_before']}→{meta['messages_after']}条, "
                  f"节省 {meta['tokens_saved']} tokens")
            buffer = pruned_buf

    print(f"\n最终统计: {auto_pruner.stats()}")


if __name__ == "__main__":
    main()
