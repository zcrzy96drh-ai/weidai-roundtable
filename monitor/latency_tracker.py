"""
延迟监控 — 各 Agent 响应耗时分解

审计复核#24 定位：本模块为实验性工具，当前未接入生产链路——
生产路径没有 start/end 调用点（此前 start_agent_turn 泄漏调用已移除），
延迟数据不落库。若需启用：在 Agent 回复前后配对调用 agent_turn() 上下文
并将 breakdown 写入 messages 表的 llm_latency_ms/total_latency_ms。
"""
import time
from contextlib import contextmanager
# 2026-10-06 复核：移除未使用的 async_write 导入——本模块按文档定位为实验性
# 工具、当前不落库（接线方式见模块 docstring），导入会误导「已接入写库」。


class LatencyTracker:
    """延迟分解：Agent 总延迟 / LLM 调用延迟 / 工具延迟"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._timers = {}

    def start_agent_turn(self, agent_name: str) -> str:
        key = f"{agent_name}_{time.time()}"
        self._timers[key] = {
            "agent": agent_name,
            "start": time.monotonic(),   # 2026-10-06 审查修复：时长用单调钟（墙钟被 NTP 回拨会产生负延迟）
            "llm_start": None,
            "tool_start": None,
            "llm_total": 0,
            "tool_total": 0,
        }
        return key

    def start_llm(self, key: str):
        if key in self._timers:
            self._timers[key]["llm_start"] = time.monotonic()

    def end_llm(self, key: str):
        if key in self._timers and self._timers[key]["llm_start"]:
            self._timers[key]["llm_total"] += time.monotonic() - self._timers[key]["llm_start"]
            self._timers[key]["llm_start"] = None

    def start_tool(self, key: str):
        if key in self._timers:
            self._timers[key]["tool_start"] = time.monotonic()

    def end_tool(self, key: str):
        if key in self._timers and self._timers[key]["tool_start"]:
            self._timers[key]["tool_total"] += time.monotonic() - self._timers[key]["tool_start"]
            self._timers[key]["tool_start"] = None

    def end_agent_turn(self, key: str) -> dict:
        if key not in self._timers:
            return {}
        t = self._timers.pop(key)
        total = time.monotonic() - t["start"]
        breakdown = {
            "agent": t["agent"],
            "total_ms": round(total * 1000, 1),
            "llm_ms": round(t["llm_total"] * 1000, 1),
            "tool_ms": round(t["tool_total"] * 1000, 1),
            "overhead_ms": round((total - t["llm_total"] - t["tool_total"]) * 1000, 1),
        }
        return breakdown

    @contextmanager
    def agent_turn(self, agent_name: str):
        """上下文管理器，自动计时"""
        key = self.start_agent_turn(agent_name)
        try:
            yield key
        finally:
            self.end_agent_turn(key)

    @contextmanager
    def llm_call(self, agent_key: str):
        self.start_llm(agent_key)
        try:
            yield
        finally:
            self.end_llm(agent_key)
