"""
会话回放 — 完整还原群聊时间线
"""
import json
from .db import query


class SessionReplay:
    """会话回放与复盘"""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def get_timeline(self, limit: int = 0, offset: int = 0) -> list[dict]:
        """按时间返回完整消息流。

        审计修复#14：支持 LIMIT/OFFSET 分页——万级消息会话不再整表响应。
        limit=0 表示不限制（保留原语义）。

        2026-10-13（P1-37）：排序补 `id` 做稳定次序——timestamp 是浮点秒，同一轮
        多条常取到同值，等值行在 LIMIT/OFFSET 分页下顺序不保证 → 跨页重复/漏行。
        索引 idx_msg_session_time (session_id, timestamp) 仍覆盖时间前缀（同值组内
        SQLite 只会做局部排序）；扩成 (session_id, timestamp, id) 属 P2 优化，未做。
        """
        if limit and limit > 0:
            return query(
                "SELECT * FROM messages WHERE session_id=? ORDER BY timestamp, id LIMIT ? OFFSET ?",
                (self.session_id, limit, max(0, offset)))
        return query(
            "SELECT * FROM messages WHERE session_id=? ORDER BY timestamp, id",
            (self.session_id,))

    def get_recent_timeline(self, limit: int) -> list[dict]:
        """按时间倒序取最近 limit 条并转回正序（历史查看「最新消息」的高效路径）。

        用户反馈（查看历史会话刷新慢）：此前接口每次全量回放再切片，
        万级消息会话明显变慢。利用 (session_id, timestamp) 复合索引取尾部。

        2026-10-13（P1-37）：DESC + LIMIT 同样受同秒多行影响（取到哪几条不稳定），
        补 `id DESC` 与 get_timeline 同一排序口径。
        """
        rows = query(
            "SELECT * FROM messages WHERE session_id=? ORDER BY timestamp DESC, id DESC LIMIT ?",
            (self.session_id, max(1, limit)))
        rows.reverse()
        return rows

    def get_timeline_by_agent(self, agent_name: str) -> list[dict]:
        return query(
            "SELECT * FROM messages WHERE session_id=? AND agent_name=? ORDER BY timestamp",
            (self.session_id, agent_name))

    def get_round_summary(self, round_num: int) -> dict:
        """单轮摘要"""
        msgs = query(
            "SELECT * FROM messages WHERE session_id=? AND round_num=? ORDER BY timestamp",
            (self.session_id, round_num))
        speakers = list(set(m["agent_name"] for m in msgs))
        tokens = sum((m["input_tokens"] or 0) + (m["output_tokens"] or 0) for m in msgs)
        # E-5 修复：token_usage 无 round_num 列，此前按会话全量 SUM → 每轮都显示
        # 整场累计。改用该轮消息的时间窗过滤（token_usage 与 messages 同源写库，
        # timestamp 一致，近似按轮）。
        if msgs:
            ts_min = min(m["timestamp"] or 0 for m in msgs)
            ts_max = max(m["timestamp"] or 0 for m in msgs)
            costs = query(
                "SELECT SUM(cost_rmb) as total FROM token_usage "
                "WHERE session_id=? AND timestamp>=? AND timestamp<=?",
                (self.session_id, ts_min, ts_max))
        else:
            costs = []
        return {
            "round_num": round_num,
            "message_count": len(msgs),
            "speakers": speakers,
            "total_tokens": tokens,
            "total_cost_rmb": round(costs[0]["total"], 4) if costs and costs[0]["total"] else 0,
            "messages": msgs,
        }

    #: 2026-10-06 复核：全量回放硬上限——此前整表载入内存并整包 JSON 序列化，
    #: 数万条的会话单次请求可达上百 MB（Dashboard 进程 OOM 面）。截断时带
    #: truncated/total_messages 标志，调用方可提示「仅展示前 N 条」。
    _REPLAY_MAX_MESSAGES = 20000

    #: 2026-10-13（P1-37）：三张附属表（topic_log / speaker_selection / anomaly_log）
    #: 此前无界——单请求可返回数十 MB；与 messages 同款上限，截断时如实置 truncated。
    _REPLAY_MAX_AUX_ROWS = 20000

    def get_full_replay(self) -> dict:
        """完整回放数据，可用于前端渲染（超上限截断，truncated=True）。"""
        total = query("SELECT COUNT(*) as cnt FROM messages WHERE session_id=?",
                      (self.session_id,))[0]["cnt"]
        timeline = self.get_timeline(limit=self._REPLAY_MAX_MESSAGES)
        topics = query(
            "SELECT * FROM topic_log WHERE session_id=? ORDER BY id LIMIT ?",
            (self.session_id, self._REPLAY_MAX_AUX_ROWS))
        selections = query(
            "SELECT * FROM speaker_selection WHERE session_id=? ORDER BY round_num LIMIT ?",
            (self.session_id, self._REPLAY_MAX_AUX_ROWS))
        anomalies = query(
            "SELECT * FROM anomaly_log WHERE session_id=? ORDER BY timestamp, id LIMIT ?",
            (self.session_id, self._REPLAY_MAX_AUX_ROWS))
        # 2026-10-13（P1-37）：附属表打满上限也视为截断（调用方已按 truncated 提示）
        aux_truncated = any(len(rows) >= self._REPLAY_MAX_AUX_ROWS
                            for rows in (topics, selections, anomalies))

        return {
            "session_id": self.session_id,
            "message_count": len(timeline),
            "total_messages": total,
            "truncated": total > len(timeline) or aux_truncated,
            "timeline": timeline,
            "topic_tracking": topics,
            "speaker_selections": selections,
            "anomalies": anomalies,
        }

    def export_json(self) -> str:
        """导出为 JSON 字符串"""
        return json.dumps(self.get_full_replay(), ensure_ascii=False, default=str, indent=2)
