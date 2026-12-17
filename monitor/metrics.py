"""
指标导出 — Prometheus / OpenTelemetry 兼容格式
"""
import time
from .db import query, get_dropped_writes


def _escape_label(v) -> str:
    """Prometheus 标签值转义（审计复核#21：防引号/换行注入指标文本）"""
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class MetricsExporter:
    """Prometheus text format 指标导出"""

    @staticmethod
    def get_prometheus_metrics(session_id: str = None) -> str:
        """生成 Prometheus 文本格式的指标"""
        lines = []
        now_ms = int(time.time() * 1000)
        session_filter = f"session_id={session_id}" if session_id else None

        # 活跃会话数（2026-10-06 审查修复：session 过滤时此前仍报全局数，与同快照
        # 其它指标口径不一致）
        if session_filter:
            rows = query("SELECT COUNT(*) as cnt FROM sessions WHERE status='active' AND id=?",
                         (session_id,))
        else:
            rows = query("SELECT COUNT(*) as cnt FROM sessions WHERE status='active'")
        lines.append(f"# HELP monitor_active_sessions 活跃会话数")
        lines.append(f"# TYPE monitor_active_sessions gauge")
        lines.append(f"monitor_active_sessions {rows[0]['cnt']} {now_ms}")

        # 消息总数
        if session_filter:
            rows = query("SELECT COUNT(*) as cnt FROM messages WHERE session_id=?", (session_id,))
        else:
            rows = query("SELECT COUNT(*) as cnt FROM messages")
        lines.append(f"# HELP monitor_message_total 消息总数")
        lines.append(f"# TYPE monitor_message_total counter")
        lines.append(f"monitor_message_total {rows[0]['cnt']} {now_ms}")

        # Token 消耗（审计复核第二轮：session 过滤统一作用于 token/成本聚合，
        # 此前传 session_id 时仍是全库聚合，与接口语义不符）
        if session_filter:
            rows = query("SELECT SUM(input_tokens) as in_tok, SUM(output_tokens) as out_tok "
                         "FROM token_usage WHERE session_id=?", (session_id,))
        else:
            rows = query("SELECT SUM(input_tokens) as in_tok, SUM(output_tokens) as out_tok FROM token_usage")
        r = rows[0]
        lines.append(f"# HELP monitor_token_input_total 输入 Token 总量")
        lines.append(f"# TYPE monitor_token_input_total counter")
        lines.append(f"monitor_token_input_total {r['in_tok'] or 0} {now_ms}")
        lines.append(f"# HELP monitor_token_output_total 输出 Token 总量")
        lines.append(f"# TYPE monitor_token_output_total counter")
        lines.append(f"monitor_token_output_total {r['out_tok'] or 0} {now_ms}")

        # 成本
        if session_filter:
            rows = query("SELECT SUM(cost_rmb) as total_cost FROM token_usage WHERE session_id=?",
                         (session_id,))
        else:
            rows = query("SELECT SUM(cost_rmb) as total_cost FROM token_usage")
        lines.append(f"# HELP monitor_cost_rmb_total 累计费用(元)")
        lines.append(f"# TYPE monitor_cost_rmb_total counter")
        lines.append(f"monitor_cost_rmb_total {rows[0]['total_cost'] or 0} {now_ms}")

        # API 调用统计（审计复核#21：标签值转义，防指标文本注入）
        for r in query("SELECT * FROM api_status"):
            b = _escape_label(r["backend"])
            lines.append(f"monitor_api_calls_total{{backend=\"{b}\"}} {r['total_calls']} {now_ms}")
            lines.append(f"monitor_api_errors_total{{backend=\"{b}\"}} {r['error_calls']} {now_ms}")
            lines.append(f"monitor_api_latency_avg{{backend=\"{b}\"}} {r['avg_latency_ms']} {now_ms}")

        # 活跃告警
        rows = query("SELECT COUNT(*) as cnt FROM alerts WHERE is_resolved=0")
        lines.append(f"# HELP monitor_active_alerts 活跃告警数")
        lines.append(f"# TYPE monitor_active_alerts gauge")
        lines.append(f"monitor_active_alerts {rows[0]['cnt']} {now_ms}")

        # P3：监控自身的写入健康度 —— 此前该计数无任何出口，丢了多少数据没人知道
        lines.append("# HELP monitor_dropped_writes_total 写队列满而丢弃的条数（累计）")
        lines.append("# TYPE monitor_dropped_writes_total counter")
        lines.append(f"monitor_dropped_writes_total {get_dropped_writes()} {now_ms}")

        # N12：异常明细计数 —— anomaly_log 此前只写不读（黑洞），此处给出指标出口
        if session_id:
            anom = query("SELECT severity, COUNT(*) as cnt FROM anomaly_log "
                         "WHERE session_id=? GROUP BY severity", (session_id,))
        else:
            anom = query("SELECT severity, COUNT(*) as cnt FROM anomaly_log GROUP BY severity")
        lines.append("# HELP monitor_anomaly_total 异常明细条数（按严重度）")
        lines.append("# TYPE monitor_anomaly_total gauge")
        for r in anom:
            sev = _escape_label(r["severity"] or "warning")
            lines.append(f'monitor_anomaly_total{{severity="{sev}"}} {r["cnt"]} {now_ms}')

        return "\n".join(lines) + "\n"

    @staticmethod
    def get_json_snapshot(session_id: str = None) -> dict:
        """JSON 格式快照，供 Dashboard 消费；指定 session_id 时仅统计该会话。"""
        where = "WHERE session_id=?" if session_id else ""
        params = (session_id,) if session_id else ()
        cost_rows = query(f"SELECT SUM(cost_rmb) as total FROM token_usage {where}", params)
        token_rows = query(f"SELECT SUM(input_tokens) as in_tok, SUM(output_tokens) as out_tok FROM token_usage {where}", params)
        msg_rows = query(f"SELECT COUNT(*) as cnt FROM messages {where}", params)
        if session_id:
            session_rows = query("SELECT COUNT(*) as cnt FROM sessions WHERE id=? AND status='active'", (session_id,))
        else:
            session_rows = query("SELECT COUNT(*) as cnt FROM sessions WHERE status='active'")

        return {
            "timestamp": time.time(),
            "active_sessions": session_rows[0]["cnt"],
            "total_messages": msg_rows[0]["cnt"],
            "total_tokens": {
                "input": token_rows[0]["in_tok"] or 0,
                "output": token_rows[0]["out_tok"] or 0,
            },
            "total_cost_rmb": round(cost_rows[0]["total"] or 0, 4),
            "api_status": [dict(r) for r in query("SELECT * FROM api_status")],
            # 2026-10-06 复核：加界（Dashboard 每 5s 轮询；去重键膨胀时不再整表返回）
            "active_alerts": [dict(r) for r in query(
                "SELECT * FROM alerts WHERE is_resolved=0 "
                "ORDER BY created_at DESC LIMIT 200")],
            # N12：最近异常明细 —— anomaly_log 此前只有写入路径，Dashboard 拿不到
            "recent_anomalies": [dict(r) for r in query(
                f"SELECT * FROM anomaly_log {where} ORDER BY id DESC LIMIT 20", params)],
            # P3：写队列丢弃计数（监控数据完整性信号）
            "dropped_writes": get_dropped_writes(),
        }
