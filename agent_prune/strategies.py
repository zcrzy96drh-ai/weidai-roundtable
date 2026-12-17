"""
AgentPrune 裁剪策略
支持多种上下文裁剪算法，减少多 Agent 对话的 token 消耗
"""
import re
from typing import Any
from collections import defaultdict


class PruneStrategy:
    """裁剪策略基类"""

    name = "base"

    def prune(self, messages: list[dict], max_tokens: int,
              system_message: str = "") -> list[dict]:
        """返回裁剪后的消息列表"""
        raise NotImplementedError


class SlidingWindowStrategy(PruneStrategy):
    """滑动窗口：保留最近 N 条消息"""

    name = "sliding_window"

    def __init__(self, window_size: int = 20):
        # 审计修复#11：window_size=0 语义反转（返回全部）——钳制为最小 1
        self.window_size = max(1, window_size)

    def prune(self, messages: list[dict], max_tokens: int,
              system_message: str = "") -> list[dict]:
        result = messages[-self.window_size:]
        # P1 修复：滑动窗口也要遵守 max_tokens 预算，超出时从旧消息开始丢弃
        return _enforce_budget(result, max_tokens, system_message)


class TokenBudgetStrategy(PruneStrategy):
    """Token 预算：从最新消息往前加，直到达到 token 上限"""

    name = "token_budget"

    def __init__(self, budget_ratio: float = 0.8):
        """
        budget_ratio: 占 max_tokens 的比例，留给 system prompt 和 response 空间
        """
        self.budget_ratio = budget_ratio

    def prune(self, messages: list[dict], max_tokens: int,
              system_message: str = "") -> list[dict]:
        budget = int(max_tokens * self.budget_ratio)
        # 扣除 system message
        sys_tokens = estimate_tokens(system_message)
        available = budget - sys_tokens

        kept = []
        total = 0
        for msg in reversed(messages):
            tok = estimate_tokens(str(msg.get("content", "")))
            # 审计修复#11：负预算/单条超大消息不再整条丢弃——
            # 至少保留最近一条，避免裁剪后上下文为空
            if total + tok > available and kept:
                break
            kept.insert(0, msg)
            total += tok
        return kept


class SemanticSummaryStrategy(PruneStrategy):
    """语义摘要：保留 system + 关键消息 + 最近消息 + 摘要中间部分"""

    name = "semantic_summary"

    def __init__(self, keep_recent: int = 10, keep_first: int = 2):
        self.keep_recent = keep_recent
        self.keep_first = keep_first

    def prune(self, messages: list[dict], max_tokens: int,
              system_message: str = "") -> list[dict]:
        n = len(messages)
        if n <= self.keep_recent + self.keep_first:
            return _enforce_budget(messages, max_tokens, system_message)

        head = messages[:self.keep_first]
        tail = messages[-self.keep_recent:]
        middle = messages[self.keep_first:-self.keep_recent]

        if not middle:
            return _enforce_budget(head + tail, max_tokens, system_message)

        # 对中间部分生成压缩摘要
        summary_content = self._summarize_middle(middle, max_tokens, system_message, head, tail)
        summary_msg = {
            # 审计修复#12：摘要回填 role=user——被裁剪消息中的指令性语句
            # 不得升级为系统指令（防提示注入升级）
            "role": "user",
            "content": f"[历史对话摘要 (省略 {len(middle)} 条消息)]: {summary_content}",
            "name": "pruner",
        }
        # P1 修复：语义摘要整体仍可能超预算，强制截断至预算内
        return _enforce_budget(head + [summary_msg] + tail, max_tokens, system_message)

    def _summarize_middle(self, messages: list[dict], max_tokens: int = 0,
                          system_message: str = "", head: list = None,
                          tail: list = None) -> str:
        """本地规则提取关键信息（不调用 LLM，零开销）。

        P1 修复：若给定 max_tokens，会按剩余预算截断摘要长度，避免单条摘要撑爆上下文。
        """
        key_points = []

        # 计算摘要可占用的 token 预算
        summary_budget = 0
        if max_tokens and max_tokens > 0:
            fixed = estimate_tokens(system_message)
            fixed += sum(estimate_tokens(str(m.get("content", ""))) for m in (head or []))
            fixed += sum(estimate_tokens(str(m.get("content", ""))) for m in (tail or []))
            summary_budget = max(1, max_tokens - fixed)

        for msg in messages:
            content = str(msg.get("content", ""))
            speaker = msg.get("name", "unknown")

            # 提取代码块
            code_blocks = re.findall(r'```\w*\s*(.*?)```', content, re.DOTALL)
            for cb in code_blocks[:1]:
                key_points.append(f"[{speaker}] 代码: {cb[:200]}...")

            # 提取决策/结论关键词
            if re.search(r'(结论|决定|方案|最终|确认|OK|完成|通过)', content):
                sentences = re.split(r'[。\n]', content)
                for s in sentences:
                    if re.search(r'(结论|决定|方案|最终|确认|OK|完成|通过)', s):
                        key_points.append(f"[{speaker}] {s.strip()[:200]}")
                        break

        if not key_points:
            # 取每条消息的前 100 字符
            for msg in messages[:3]:
                content = str(msg.get("content", ""))
                key_points.append(f"[{msg.get('name', '?')}] {content[:150]}...")

        joined = " | ".join(key_points[:10])
        # P1 修复：按预算截断摘要文本（中文字符按 ~1.5 字/token 估算）
        if summary_budget > 0:
            max_chars = int(summary_budget * 1.5)
            joined = joined[:max_chars]
        return joined


class ImportanceWeightedStrategy(PruneStrategy):
    """重要性加权：按消息"重要性"排序，保留高分消息 + 最近消息"""

    name = "importance_weighted"

    def __init__(self, keep_recent: int = 10, keep_important: int = 10):
        self.keep_recent = keep_recent
        self.keep_important = keep_important

    def prune(self, messages: list[dict], max_tokens: int,
              system_message: str = "") -> list[dict]:
        n = len(messages)
        if n <= self.keep_recent + self.keep_important:
            return _enforce_budget(messages, max_tokens, system_message)

        recent = messages[-self.keep_recent:]
        rest = messages[:-self.keep_recent]

        # 审计修复#11：tool_call↔tool_result 配对保护——
        # function/tool 结果与其前的调用消息作为不可分割块参与取舍，
        # 避免按分数重排/丢弃拆散配对（孤儿 tool_call → API 400）
        # F-8 修复：此前判断条件写反——遇到**非** function/tool 就闭合，
        # 结果是 tool_call 自成一组的结尾、tool_result 单独成组，配对保护
        # 实际未生效。正确语义：组在 tool 结果处闭合（其前的 tool_call
        # 天然包含在本组内）。
        groups = []
        buf = []
        for m in rest:
            buf.append(m)
            if str(m.get("role", "")) in ("function", "tool"):
                groups.append(buf)
                buf = []
        if buf:
            groups.append(buf)

        scored = sorted(
            enumerate(groups),
            key=lambda x: sum(self._score(m) for m in x[1]),
            reverse=True)
        important = []
        for _gi, g in scored[:self.keep_important]:
            important.extend(g)

        # 恢复原始顺序（按在 rest 中的位置）
        pos = {id(m): i for i, m in enumerate(rest)}
        important.sort(key=lambda m: pos.get(id(m), 0))

        merged = important + recent
        # 去重（保持顺序）
        seen = set()
        result = []

        def _msg_key(m: dict):
            # P1 修复：使用前 100 字符会误删前 100 字符相同的不同消息，改为完整键
            # F-8 修复：tool_call 消息 content 常为 None——多条不同 tool_call
            # 的 (role,name,content) 键完全相同 → 去重误删；键补 tool_calls 摘要
            tc = m.get("tool_calls")
            tc_sig = ""
            if isinstance(tc, list):
                tc_sig = str([(t.get("id"), t.get("function", {}).get("name"),
                               t.get("function", {}).get("arguments"))
                              for t in tc if isinstance(t, dict)])
            return (str(m.get("role", "")), str(m.get("name", "")),
                    str(m.get("content", "")), tc_sig)

        for m in merged:
            key = _msg_key(m)
            if key not in seen:
                seen.add(key)
                result.append(m)

        # P1 修复：重要性加权结果仍可能超出预算，强制截断
        return _enforce_budget(result, max_tokens, system_message)

    def _score(self, msg: dict) -> float:
        """计算消息重要性分数"""
        content = str(msg.get("content", ""))
        role = str(msg.get("role", ""))
        score = 0.0

        # 角色加权
        if role in ("system", "function", "tool"):
            score += 0.5

        # 包含代码块
        if "```" in content:
            score += 2.0

        # 包含数字/结构化内容
        score += len(re.findall(r'\d+', content)) * 0.05

        # 包含决策关键词
        decision_words = r'(必须|一定|关键|重要|注意|错误|修复|完成|通过|结论|方案|应该|需要)'
        score += len(re.findall(decision_words, content)) * 0.3

        # 长度惩罚（太快短的可能是闲聊）
        if len(content) > 200:
            score += 1.0
        elif len(content) < 20:
            score -= 0.5

        return score


# ===== Token 估算 =====

def estimate_tokens(text: str) -> int:
    """简单 token 估算：中文 ~1.5 字/token, 英文 ~4 字/token"""
    chinese_chars = len(re.findall(r'[一-鿿]', text))
    other_chars = len(text) - chinese_chars
    return max(1, int(chinese_chars / 1.5 + other_chars / 4))


def _token_count(messages: list[dict], system_message: str = "") -> int:
    """估算消息列表（含 system prompt）的总 token 数"""
    total = estimate_tokens(system_message)
    for m in messages:
        total += estimate_tokens(str(m.get("content", "")))
    return total


def _enforce_budget(messages: list[dict], max_tokens: int,
                    system_message: str = "") -> list[dict]:
    """P1 修复：保证总 token 不超过 max_tokens。从旧消息开始丢弃非 system 消息；
    若全部丢弃仍超预算，则至少保留最近一条非 system 消息，避免上下文为空。

    2026-10-06 复核：改增量计算——原每丢一条都全量重扫 token 数并重建索引表
    （长上下文下 O(n²) 次 estimate_tokens 调用）；现单次求和后按序扣减推进，
    丢弃集合与「从最旧开始、至少留一条非 system」的原语义逐条等价。
    """
    if max_tokens <= 0:
        return messages
    result = list(messages)
    total = _token_count(result, system_message)
    if total <= max_tokens:
        return result
    droppable = [i for i, m in enumerate(result) if (m.get("role") or "") != "system"]
    dropped = set()
    for i in droppable[:-1]:          # 至少保留最近一条非 system（原 break 语义）
        if total <= max_tokens:
            break
        total -= estimate_tokens(str(result[i].get("content", "")))
        dropped.add(i)
    if not dropped:
        return result
    return [m for i, m in enumerate(result) if i not in dropped]


# ===== 策略注册表 =====

STRATEGY_REGISTRY: dict[str, type[PruneStrategy]] = {
    "sliding_window": SlidingWindowStrategy,
    "token_budget": TokenBudgetStrategy,
    "semantic_summary": SemanticSummaryStrategy,
    "importance_weighted": ImportanceWeightedStrategy,
}
