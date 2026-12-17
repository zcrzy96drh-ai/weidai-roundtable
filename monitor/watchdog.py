"""失联 / ERROR_SPIKE 周期巡检（2026-10-13 修复 P1-35）

背景：`health_checker.check_timeouts`、`alert_manager.check_agent_oos` 全仓**零调用**
——`agent_health.last_heartbeat` 有写入但没人比对，「Agent 失联」与「ERROR_SPIKE」
两条 critical 告警链路整体不可达（监控数据照写，告警永远不响）。本模块是那条链路的
唯一入口：由 `monitor/db.py::_cleanup_loop` 每分钟节流调用一次 `run_periodic_checks()`。

三条纪律：
1. **全部依赖函数内 import**——本模块被 `monitor.db._cleanup_loop` 调用，而
   health_checker / alert_manager / llm_tracer 都 import 本包的 db；模块级 import
   会成环（db → watchdog → health_checker → db）。
2. **绝不抛异常**：调用方是后台守护线程（顺带承担会话清理节拍），一抛整条巡检链失效。
   每个子步骤各自 try/except + 留痕。
3. **只对 status='active' 的会话告警**：已结束/已删除会话的 agent 行会一直停在
   alive，否则每次启动都会给全部历史 Agent 补发一轮 critical 失联告警（告警风暴）。
"""
import time
import logging

_log = logging.getLogger("monitor.watchdog")

# 巡检节拍：默认 60s 内只跑一轮（调用方也按分钟调用，双保险；force=True 供测试）
_MIN_INTERVAL_SECONDS = 60.0
_last_run = 0.0

# 错误率判定所需的最小调用量：1 次调用失败 = 100% 会把首次调用的偶发失败
# 报成 critical；趋势指标需要样本量
_MIN_CALLS_FOR_ERROR_SPIKE = 5


def run_periodic_checks(force: bool = False) -> dict:
    """跑一轮「Agent 失联 + ERROR_SPIKE」巡检。

    返回本轮统计（便于调用方/测试断言）：
    ``{"skipped", "active_sessions", "timed_out", "oos", "error_spike", "errors"}``。

    2026-10-13（P1-35）：这些检查此前的调用方数量为 0（见模块 docstring），
    现由 `monitor.db._cleanup_loop` 每分钟调一次。
    """
    global _last_run
    now = time.time()
    if not force and now - _last_run < _MIN_INTERVAL_SECONDS:
        return {"skipped": True}
    _last_run = now

    result = {"skipped": False, "active_sessions": 0, "timed_out": 0,
              "oos": 0, "error_spike": 0, "errors": 0}

    # —— 依赖全部函数内 import（见模块 docstring 第 1 条）——
    from .db import query          # noqa: F401（函数内 import 防循环依赖）
    from .health_checker import HealthChecker
    from .alert_manager import AlertManager
    from .llm_tracer import LLMTracer

    # 当前仍活跃的会话集合：失联/错误率告警都只对它发（见模块 docstring 第 3 条）
    try:
        active = {r["id"] for r in query("SELECT id FROM sessions WHERE status='active'")}
    except Exception as e:
        # 查询失败不等于「没有活跃会话」——本轮不发告警，但必须留痕
        result["errors"] += 1
        print(f"[Watchdog] ⚠️ 读取活跃会话失败（本轮跳过告警，下轮重试）: {str(e)[:120]}")
        return result
    result["active_sessions"] = len(active)

    am = AlertManager()

    # ===== 1) Agent 失联：心跳超时判定 + 逐个告警 =====
    try:
        timed_out = HealthChecker().check_timeouts()
    except Exception as e:
        timed_out = []
        result["errors"] += 1
        print(f"[Watchdog] ⚠️ check_timeouts 失败（本轮跳过失联告警）: {str(e)[:120]}")
    result["timed_out"] = len(timed_out)
    for agent_name, session_id in timed_out:
        if session_id not in active:
            continue          # 历史会话的残留行（见模块 docstring 第 3 条）
        try:
            if am.check_agent_oos(agent_name, session_id=session_id):
                result["oos"] += 1
        except Exception as e:
            result["errors"] += 1
            print(f"[Watchdog] ⚠️ 失联告警失败 {agent_name}/{session_id}: {str(e)[:120]}")

    # ===== 2) ERROR_SPIKE：按会话聚合 LLM 链路错误率 =====
    for session_id in active:
        try:
            summary = LLMTracer(session_id).get_error_summary()
            if summary["total_calls"] < _MIN_CALLS_FOR_ERROR_SPIKE:
                continue
            if am.check_error_spike(summary["error_rate"], session_id=session_id):
                result["error_spike"] += 1
        except Exception as e:
            result["errors"] += 1
            print(f"[Watchdog] ⚠️ 错误率巡检失败 {session_id}: {str(e)[:120]}")

    if result["oos"] or result["error_spike"]:
        print(f"[Watchdog] 本轮巡检告警：失联 {result['oos']} 条 / "
              f"ERROR_SPIKE {result['error_spike']} 条"
              f"（判定超时 {result['timed_out']} 个 Agent，活跃会话 "
              f"{result['active_sessions']} 个）")
    return result
