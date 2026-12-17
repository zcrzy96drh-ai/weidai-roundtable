"""
Token 统计 — 按 Agent / 会话 / 模型维度 (不计费)
"""
import time
from .db import checked_write, query
from engine.identities import storage_name  # N6：落库匿名（anonymize_storage）


def _checked_write(sql: str, params: tuple, label: str) -> bool:
    """P1-high：监控写队列满时打印告警，避免关键监控数据静默丢失。

    2026-10-06 复核：实现收敛到 monitor.db.checked_write（三模块同份副本去重）。
    """
    return checked_write(sql, params, label, tag="CostTracker")


class CostTracker:
    """Token 消耗统计（仅计数，不计费）"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._model = "unknown"

    def record_tokens(self, agent_name: str, input_tokens: int, output_tokens: int,
                      model: str = None):
        model = model or self._model
        # P1-high：token 用量是阈值告警的基础，写失败需被感知
        _checked_write(
            """INSERT INTO token_usage
               (session_id,agent_name,model,input_tokens,output_tokens,cost_rmb,timestamp)
               VALUES (?,?,?,?,?,0,?)""",
            (self.session_id, storage_name(agent_name), storage_name(model),
             input_tokens, output_tokens, time.time()),
            "token_usage"
        )

    def get_session_cost(self) -> dict:
        """会话 Token 统计"""
        rows = query(
            "SELECT agent_name,model,SUM(input_tokens) as in_tok,SUM(output_tokens) as out_tok FROM token_usage WHERE session_id=? GROUP BY agent_name,model",
            (self.session_id,))
        total_in = sum(r["in_tok"] or 0 for r in rows)
        total_out = sum(r["out_tok"] or 0 for r in rows)
        return {
            "by_agent_model": rows,
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cost_rmb": 0,  # 保持兼容
        }

    def get_realtime_burn_rate(self, window_seconds: float = 60) -> float:
        cutoff = time.time() - window_seconds
        rows = query(
            "SELECT SUM(input_tokens+output_tokens) as total FROM token_usage WHERE session_id=? AND timestamp>?",
            (self.session_id, cutoff))
        total = rows[0]["total"] if rows and rows[0]["total"] else 0
        return round(total / (window_seconds / 60), 1) if window_seconds > 0 else 0
