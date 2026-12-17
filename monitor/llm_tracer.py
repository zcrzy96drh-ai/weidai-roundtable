"""
LLM 调用链路追踪 — 每次 API 调用的详细记录
"""
import time
import uuid
from .db import checked_write, query
from engine.identities import storage_name  # N6：落库匿名（anonymize_storage）


def _checked_write(sql: str, params: tuple, label: str) -> bool:
    """P1-high：监控写队列满时打印告警，避免关键监控数据静默丢失。

    2026-10-06 复核：实现收敛到 monitor.db.checked_write（三模块同份副本去重）。
    """
    return checked_write(sql, params, label, tag="LLMTracer")


class LLMTracer:
    """记录每次 LLM 调用的 prompt/参数/耗时/状态"""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def trace(self, agent_name: str, model: str, prompt_length: int,
              system_prompt_length: int = 0, temperature: float = 0,
              retry_count: int = 0, latency_ms: float = 0,
              status: str = "success", error_msg: str = "") -> str:
        trace_id = str(uuid.uuid4())[:12]
        # P1-high：LLM 调用链路与错误率统计依赖此表，写失败需被感知
        # 2026-10-06 审查修复：error_msg 此前原样落库——上游报错常回显
        # 账号标识/AccessKey（实测），诊断包外发面全靠下游列掩码兜不住。
        # sink 侧统一再过一遍凭据脱敏（调用方大多已洗，这里是纵深防御）。
        # 2026-10-13（P1-36）：脱敏失败改 fail-closed——此前 `except: pass` 让
        # redact 不可导入/抛错时的**上游错误原文**（常回显账号标识/AccessKey）
        # 原样落库且无任何日志。现在改写占位符并留痕（与 db.py:59-64 同一范式）。
        try:
            from redact import scrub_credentials as _scrub
            error_msg = _scrub(str(error_msg or ""))
        except Exception as e:
            error_msg = "<(脱敏失败，已丢弃原文)>"
            print(f"[LLMTracer] ⚠️ error_msg 脱敏失败，已丢弃原文（不落库）: {str(e)[:120]}")
        _checked_write(
            """INSERT INTO llm_traces
               (id,session_id,agent_name,model,prompt_length,system_prompt_length,
                temperature,retry_count,latency_ms,status,error_msg,timestamp)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trace_id, self.session_id, storage_name(agent_name),
             storage_name(model) if model else model, prompt_length,
             system_prompt_length, temperature, retry_count, latency_ms,
             status, error_msg, time.time()),
            "llm_traces"
        )
        return trace_id

    def get_slowest_calls(self, limit: int = 10) -> list[dict]:
        return query(
            "SELECT * FROM llm_traces WHERE session_id=? ORDER BY latency_ms DESC LIMIT ?",
            (self.session_id, limit))

    def get_error_summary(self) -> dict:
        rows = query(
            "SELECT status, COUNT(*) as cnt, AVG(latency_ms) as avg_latency FROM llm_traces WHERE session_id=? GROUP BY status",
            (self.session_id,))
        success = sum(r["cnt"] for r in rows if r["status"] == "success")
        error = sum(r["cnt"] for r in rows if r["status"] != "success")
        total = success + error
        return {"total_calls": total, "success": success, "error": error,
                "error_rate": round(error / total, 4) if total else 0,
                "by_status": rows}
