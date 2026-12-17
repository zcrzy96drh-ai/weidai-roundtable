"""
AgentPrune — 多智能体上下文裁剪系统

解决多 Agent 群聊中每轮携带全量历史的 token 爆炸问题。
支持 4 种裁剪策略，可灵活组合。

用法:
    from agent_prune import AgentPruner
    pruner = AgentPruner(strategy="token_budget", max_tokens=8000)
    pruned_msgs, meta = pruner.prune(messages, system_prompt)
"""
from .pruner import AgentPruner, AutoPruningMixin
from .strategies import (
    SlidingWindowStrategy,
    TokenBudgetStrategy,
    SemanticSummaryStrategy,
    ImportanceWeightedStrategy,
    STRATEGY_REGISTRY,
    estimate_tokens,
)

__all__ = [
    "AgentPruner",
    "AutoPruningMixin",
    "SlidingWindowStrategy",
    "TokenBudgetStrategy",
    "SemanticSummaryStrategy",
    "ImportanceWeightedStrategy",
    "STRATEGY_REGISTRY",
    "estimate_tokens",
]
