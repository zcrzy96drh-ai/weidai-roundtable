"""
AgentPrune 核心 — 自动裁剪 Agent 对话上下文
解决多 Agent 群聊中历史消息爆炸导致的 token 浪费和上下文溢出
"""
import re
import time
import threading
from typing import Optional
from .strategies import (
    STRATEGY_REGISTRY, PruneStrategy, TokenBudgetStrategy, estimate_tokens
)

# 尝试导入监控（2026-10-06 复核：先直连导入，失败才做 sys.path 兜底——
# 原实现无条件向全局 sys.path 插项目根，import 副作用面过大）
try:
    from monitor.db import async_write
    HAS_MONITOR = True
except ImportError:  # 独立运行（不在项目根）时的兜底
    try:
        from pathlib import Path
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from monitor.db import async_write
        HAS_MONITOR = True
    except ImportError:
        HAS_MONITOR = False


def _sum_tokens(messages: list[dict], system_prompt: str = "") -> int:
    """消息列表 + system prompt 的 token 估算合计（模块内唯一求和式）。

    2026-10-06 复核：本文件 estimate_usage / prune（前后各一次）三处逐字重复
    同一求和循环——提取一处；与 strategies._token_count 同式但保持独立
    （原语层不引入跨模块依赖）。
    """
    total = estimate_tokens(system_prompt)
    for m in messages:
        total += estimate_tokens(str(m.get("content", "")))
    return total


class AgentPruner:
    """
    Agent 上下文裁剪器

    用法:
        pruner = AgentPruner(strategy="token_budget", max_tokens=8000)
        pruned_messages = pruner.prune(agent.oai_messages, system_prompt)
    """

    def __init__(self, strategy: str = "token_budget", max_tokens: int = 8000,
                 warn_at_ratio: float = 0.85, auto_prune: bool = True):
        """
        strategy: 裁剪策略 — sliding_window | token_budget | semantic_summary | importance_weighted
        max_tokens: 模型最大 context token 数
        warn_at_ratio: 使用率超过此比例时触发裁剪
        auto_prune: 是否自动裁剪
        """
        self.max_tokens = max_tokens
        self.warn_at_ratio = warn_at_ratio
        self.auto_prune = auto_prune

        strat_cls = STRATEGY_REGISTRY.get(strategy, TokenBudgetStrategy)
        self.strategy: PruneStrategy = strat_cls()
        self._prune_stats = {"total_pruned": 0, "tokens_saved": 0, "last_prune_time": 0}
        self._stats_lock = threading.Lock()

    def estimate_usage(self, messages: list[dict], system_prompt: str = "") -> float:
        """估算当前上下文使用率 (0~1)"""
        total = _sum_tokens(messages, system_prompt)
        if self.max_tokens <= 0:
            return 1.0
        return min(total / self.max_tokens, 1.0)

    def needs_prune(self, messages: list[dict], system_prompt: str = "") -> bool:
        """是否需要裁剪"""
        return self.estimate_usage(messages, system_prompt) > self.warn_at_ratio

    def prune(self, messages: list[dict], system_prompt: str = "") -> tuple[list[dict], dict]:
        """
        执行裁剪，返回 (剪后消息, 裁剪元信息)
        """
        # 2026-10-06 复核：单次求和派生 usage 与裁剪判定——原实现 estimate_usage
        # 之后 needs_prune() 内部又全量扫一遍，加上前后 original/after 两次，
        # 单次 prune 最多做 4 遍全上下文 token 估算。
        original_tokens = _sum_tokens(messages, system_prompt)
        usage_before = (min(original_tokens / self.max_tokens, 1.0)
                        if self.max_tokens > 0 else 1.0)

        if not self.auto_prune or usage_before <= self.warn_at_ratio:
            return messages, {"pruned": False, "usage": round(usage_before, 3)}

        original_count = len(messages)

        pruned = self.strategy.prune(messages, self.max_tokens, system_prompt)

        after_tokens = _sum_tokens(pruned, system_prompt)

        removed = original_count - len(pruned)
        saved = original_tokens - after_tokens

        with self._stats_lock:
            self._prune_stats["total_pruned"] += removed
            self._prune_stats["tokens_saved"] += saved
            self._prune_stats["last_prune_time"] = time.time()

        meta = {
            "pruned": True,
            "strategy": self.strategy.name,
            "messages_before": original_count,
            "messages_after": len(pruned),
            "removed": removed,
            "tokens_saved": saved,
            "usage_before": round(usage_before, 3),
            # L-2 修复：max_tokens=0 时此前除零崩溃
            "usage_after": round(after_tokens / self.max_tokens, 3) if self.max_tokens > 0 else 1.0,
        }

        # 写入监控
        if HAS_MONITOR:
            async_write(
                """INSERT INTO anomaly_log
                   (session_id,agent_name,anomaly_type,detail,severity,timestamp)
                   VALUES (?,?,?,?,?,?)""",
                ("pruner", "pruner", "context_pruned",
                 f"裁剪 {removed} 条消息，节省 {saved} tokens (策略: {self.strategy.name})",
                 "info", time.time())
            )

        return pruned, meta

    def stats(self) -> dict:
        with self._stats_lock:
            return dict(self._prune_stats)


class AutoPruningMixin:
    """
    Mixin: 自动裁剪的 Agent 能力
    可注入任何 AutoGen Agent 实现自动上下文裁剪

    用法:
        class MyAgent(AutoPruningMixin, AssistantAgent):
            def __init__(self, ...):
                super().__init__(...)
                self.init_pruner(max_tokens=8192)
    """

    def init_pruner(self, strategy: str = "token_budget", max_tokens: int = 8192,
                    auto_prune: bool = True):
        self._pruner = AgentPruner(strategy=strategy, max_tokens=max_tokens,
                                   auto_prune=auto_prune)

    def get_pruned_context(self, system_prompt: str = "") -> list[dict]:
        """获取裁剪后的消息上下文。

        P1 修复：仅返回裁剪结果，不再把单一展平上下文写回每个 recipient 的
        _oai_messages，避免破坏各 recipient 的独立消息结构。
        """
        # 审计修复#26：_oai_messages 读取经 autogen_adapter（0.4+ 无此属性时返回 []）
        from autogen_adapter import get_oai_messages_flat
        flat = get_oai_messages_flat(self)

        pruned, meta = self._pruner.prune(flat, system_prompt)
        return pruned

    def should_prune(self) -> bool:
        # 审计修复#26：_oai_messages 读取经 autogen_adapter
        from autogen_adapter import get_oai_messages_flat
        flat = get_oai_messages_flat(self)
        return self._pruner.needs_prune(flat)
