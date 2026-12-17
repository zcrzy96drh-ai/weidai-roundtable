"""
系统健康监控 — Agent 心跳 / API 状态 / 异常检测
"""
import time
import threading
from .db import checked_write, query  # 2026-10-06 复核：健康写入统一走 checked_write（队列满告警）
from engine.identities import storage_name  # N6：落库匿名（anonymize_storage）


class HealthChecker:
    """Agent 存活状态 & API 依赖状态"""

    def __init__(self):
        self._agents = {}  # 普通 dict，避免 WeakValueDictionary 立即回收内联 dict
        self._lock = threading.Lock()

    @staticmethod
    def _key(agent_name: str, session_id: str) -> tuple:
        """P0-CRIT：内存索引与 DB 唯一键一致 (agent_name, session_id)"""
        return (agent_name, session_id or "")

    def register_agent(self, agent_name: str, session_id: str):
        key = self._key(agent_name, session_id)
        with self._lock:
            self._agents[key] = {
                "name": agent_name,
                "session_id": session_id or "",
                "last_seen": time.time(),
                "status": "alive",
            }
        # 审计复核#14：agent_health 表此前从未 INSERT——heartbeat 的 UPDATE
        # 无行可更，心跳/失联/崩溃检测全失效。注册即落库首行。
        # 2026-10-06 复核：健康写入统一 checked_write（写队列满时有出口，不静默丢）
        # 2026-10-13（P1-38）：INSERT OR REPLACE 是 DELETE+INSERT——同一 Agent 二次
        # 注册（wrap_assistant 与 _instrument_agent 各注册一次）会把 error/timeout/
        # crash 计数清零、并把 crashed/timeout 状态复活成 alive。改为 UPSERT 只刷心跳。
        # 注：**不写冲突目标**（ON CONFLICT (agent_name,session_id)）——老库去重失败时
        # 唯一索引可能不存在（见 db.py migration 10/27），带目标会在解析期直接报
        # "does not match any PRIMARY KEY or UNIQUE constraint"，把健康写入全部打死。
        checked_write(
            """INSERT INTO agent_health
               (agent_name, session_id, last_heartbeat, status,
                error_count, timeout_count, crash_count)
               VALUES (?,?,?,'alive',0,0,0)
               ON CONFLICT DO UPDATE SET last_heartbeat=excluded.last_heartbeat""",
            (storage_name(agent_name), session_id or "", time.time()), "agent_health")

    def heartbeat(self, agent_name: str, session_id: str):
        key = self._key(agent_name, session_id)
        checked_write(
            """UPDATE agent_health SET last_heartbeat=?, status='alive'
               WHERE agent_name=? AND session_id=?""",
            # N6 口径修复：INSERT 写的是 storage_name(agent_name)（见 register_agent），
            # WHERE 必须用同一个值，否则开启匿名后 UPDATE 命中 0 行、心跳静默失效。
            # 与 record_api_call 的注释同一条规矩：INSERT 与 UPDATE 必须口径一致。
            (time.time(), storage_name(agent_name), session_id or ""), "agent_health"
        )
        with self._lock:
            if key in self._agents:
                self._agents[key]["last_seen"] = time.time()

    _COLUMN_SQL = {
        "error": "UPDATE agent_health SET error_count=error_count+1 WHERE agent_name=? AND session_id=?",
        "timeout": "UPDATE agent_health SET timeout_count=timeout_count+1 WHERE agent_name=? AND session_id=?",
        "crash": "UPDATE agent_health SET crash_count=crash_count+1 WHERE agent_name=? AND session_id=?",
    }

    def report_error(self, agent_name: str, session_id: str, error_type: str = "error"):
        sql = self._COLUMN_SQL.get(error_type)
        if sql is None:
            return
        # N6 口径修复：同上，与 register_agent 的 INSERT 保持一致
        checked_write(sql, (storage_name(agent_name), session_id or ""), "agent_health")

    def mark_crashed(self, agent_name: str, session_id: str):
        checked_write(
            "UPDATE agent_health SET status='crashed', crash_count=crash_count+1 WHERE agent_name=? AND session_id=?",
            (storage_name(agent_name), session_id or ""), "agent_health")

    def clear_error(self, agent_name: str, session_id: str):
        """N19：一次成功调用即清零失败计数并置回 alive。

        没有它的话 error_count 只增不减，N19 的「连续失败」语义就变成「累计失败」——
        一个偶发失败过的模型会被永久标灰。口径同 report_error：
        必须过 storage_name，否则 UPDATE 命中 0 行（静默失效）。
        """
        checked_write(
            "UPDATE agent_health SET error_count=0, timeout_count=0, status='alive' "
            "WHERE agent_name=? AND session_id=?",
            (storage_name(agent_name), session_id or ""), "agent_health")

    def get_agent_health(self, session_id: str) -> list[dict]:
        """N19：读某会话的健康度明细（此前 agent_health 只有写入路径，无任何读接口）。

        清单 2.2：查询失败直接传播——调用方（agent-health 路由）转成 503，
        不再伪装成「无健康数据」。
        """
        rows = query(
            "SELECT agent_name, status, error_count, timeout_count, crash_count, last_heartbeat "
            "FROM agent_health WHERE session_id=? ORDER BY agent_name", (session_id,))
        return [dict(r) for r in rows]

    def check_timeouts(self, timeout_seconds: float = 300) -> list[tuple[str, str]]:
        """返回超时的 Agent 列表（含 session_id，用于跨会话区分同名 Agent）"""
        cutoff = time.time() - timeout_seconds
        rows = query(
            "SELECT agent_name, session_id FROM agent_health WHERE last_heartbeat<? AND status='alive'",
            (cutoff,))
        if rows:
            # 2026-10-06 复核：原逐行 UPDATE（N 条写队列条目）改为一条范围 UPDATE
            # ——条件重估在 UPDATE 时刻进行：窗口内刚心跳过的行自动逃过超时标记
            #（原逐名 UPDATE 会把它们一并盖章）。注解计数由「+1 each」同样覆盖。
            checked_write(
                "UPDATE agent_health SET status='timeout', timeout_count=timeout_count+1 "
                "WHERE last_heartbeat<? AND status='alive'", (cutoff,), "agent_health")
        return [(r["agent_name"], r["session_id"] or "") for r in rows]

    # ===== API 依赖状态 =====

    def record_api_call(self, backend: str, success: bool, latency_ms: float,
                        error_type: str = ""):
        """记录对各 LLM API 的调用结果"""
        # N6：统一换算一次——INSERT 的 ON CONFLICT(backend) 与下面两处 UPDATE 的
        # WHERE backend=? 必须是同一个值，否则 UPSERT 键与更新目标对不上
        backend = storage_name(backend)
        col = "success_calls" if success else "error_calls"
        checked_write(
            f"""INSERT INTO api_status (backend,total_calls,success_calls,error_calls,
                avg_latency_ms,last_updated)
                VALUES (?,1,?,?,(?),?)
                ON CONFLICT(backend) DO UPDATE SET
                total_calls=total_calls+1,
                {col}={col}+1,
                avg_latency_ms=(avg_latency_ms*total_calls+?)/(total_calls+1),
                last_updated=?""",
            (backend, 1 if success else 0, 0 if success else 1,
             latency_ms, time.time(), latency_ms, time.time()), "api_status"
        )
        if error_type == "rate_limit":
            checked_write(
                "UPDATE api_status SET rate_limit_count=rate_limit_count+1 WHERE backend=?",
                (backend,), "api_status")
        elif error_type == "timeout":
            checked_write(
                "UPDATE api_status SET timeout_count=timeout_count+1 WHERE backend=?",
                (backend,), "api_status")

    def get_api_status(self) -> list[dict]:
        return query("SELECT * FROM api_status")
