"""
消息层监控 — 消息流水 / 发言轮次统计 / 发言选择器 / 话题跟踪
"""
import time
import uuid
import json
from typing import Optional
from .db import checked_write, query
from engine.identities import storage_name  # N6：落库匿名（anonymize_storage）


def _checked_write(sql: str, params: tuple, label: str) -> bool:
    """P1-high：监控写队列满时打印告警，避免关键监控数据静默丢失。

    2026-10-06 复核：实现收敛到 monitor.db.checked_write（三模块同份副本去重）。
    """
    return checked_write(sql, params, label, tag="MessageTracker")


class MessageTracker:
    """消息流水与发言统计"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._round = 0

    def new_round(self):
        self._round += 1

    def record_message(
        self,
        agent_name: str,
        role: str,
        content: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        llm_latency_ms: float = 0,
        total_latency_ms: float = 0,
        tool_calls: list = None,
        is_pruned: bool = False,
        display_name: str = "",  # B1-2：展示用显示名（回放不泄露底层身份）
        skills: list = None,      # 2026-09-26 P2-3：本条消息调用的 Skill 名单（落库供回放挂徽标）
        round_num: int = 0,       # 2026-10-06 复核：显式轮次（0=跟随内部计数器）——
                                  # 替代调用方改写 _round 私有状态再回滚的旧写法
    ):
        msg_id = str(uuid.uuid4())[:12]
        ts = time.time()
        _round = round_num if round_num else self._round
        # N6：落库匿名 —— 勾选 anonymize_storage 时写真名对应的显示名，
        # 未勾选则原样写真名（母平台行为完全不变）
        stored_name = storage_name(agent_name)
        # P1-high：消息流水与发言统计是监控核心，写失败需被感知
        _checked_write(
            """INSERT INTO messages (id,session_id,agent_name,role,content,content_length,
               timestamp,round_num,input_tokens,output_tokens,llm_latency_ms,total_latency_ms,
               tool_calls,is_pruned,display_name,skills_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (msg_id, self.session_id, stored_name, role, content, len(content or ""),
             ts, _round, input_tokens, output_tokens, llm_latency_ms, total_latency_ms,
             json.dumps(tool_calls or [], ensure_ascii=False), 1 if is_pruned else 0,
             display_name or "",
             json.dumps(skills or [], ensure_ascii=False)),
            "messages"
        )
        # 审计复核#15：speaker_stats 表此前从未写入——霸屏/沉默检测恒空。
        # 按 (session_id, agent_name, round) UPSERT 累加消息数与字数。
        _checked_write(
            """INSERT INTO speaker_stats (session_id,agent_name,round_num,message_count,total_chars,is_silent)
               VALUES (?,?,?,1,?,0)
               ON CONFLICT(session_id,agent_name,round_num) DO UPDATE SET
               message_count=message_count+1,
               total_chars=total_chars+excluded.total_chars""",
            (self.session_id, stored_name, _round, len(content or "")),
            "speaker_stats"
        )
        return msg_id  # P1-5：返回消息 ID（编辑接口用）

    def get_speaker_stats(self) -> list[dict]:
        """查询当前会话各 Agent 发言统计，识别霸屏/沉默"""
        return query(
            """SELECT agent_name, SUM(message_count) as total_msgs,
               SUM(total_chars) as total_chars, AVG(total_chars) as avg_chars
               FROM speaker_stats WHERE session_id=? GROUP BY agent_name
               ORDER BY total_msgs DESC""",
            (self.session_id,)
        )

    def detect_silence_dominance(self, threshold_ratio: float = 0.05) -> dict:
        """检测霸屏和沉默 Agent"""
        stats = self.get_speaker_stats()
        if not stats:
            return {"dominant": [], "silent": [], "total_rounds": self._round}
        total_msgs = sum(s["total_msgs"] for s in stats)
        if total_msgs == 0:
            return {"dominant": [], "silent": [], "total_rounds": self._round}

        dominant = []
        silent = []
        for s in stats:
            ratio = s["total_msgs"] / total_msgs
            if ratio > 0.5:
                dominant.append({"agent": s["agent_name"], "ratio": round(ratio, 3)})
            if ratio < threshold_ratio:
                silent.append({"agent": s["agent_name"], "ratio": round(ratio, 3)})
        return {"dominant": dominant, "silent": silent, "total_rounds": self._round}


class SpeakerSelector:
    """群聊发言选择器质量监控"""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def log_selection(self, round_num: int, selected: str, method: str,
                      candidates: list = None, reason: str = ""):
        # D3：落库匿名 —— 调用方（grouprun B1-2）现传的是显示名，storage_name
        # 对其是 no-op；兜底未来调用方传真名（backend id）时统一换算成存储名，
        # 与同文件 record_message 同口径（写侧换算、读侧原样展示，无 WHERE 换算问题）。
        stored_selected = storage_name(selected)
        stored_candidates = [storage_name(c) for c in (candidates or [])]
        _checked_write(
            """INSERT INTO speaker_selection
               (session_id,round_num,selected_agent,selection_method,candidates,reason,timestamp)
               VALUES (?,?,?,?,?,?,?)""",
            (self.session_id, round_num, stored_selected, method,
             json.dumps(stored_candidates, ensure_ascii=False), reason, time.time()),
            "speaker_selection"
        )

    #: P7 修复：按「谁在主导发言」归组。此前只认 auto/random/round_robin 三个
    #: 方法名，而生产实际传入的是 directive/interject/mention/mod_*/retry
    #: （见 chat_engine.select_next_speaker 的 ctx.choose 调用点）——一个都对不上，
    #: 导致三个 ratio 恒为 0.0。未知方法不归组但会在 unclassified 里如实报出，
    #: 避免将来新增选人方式被静默漏算。
    _METHOD_GROUPS = {
        # terminate = 主持人宣布结束（grouprun._end），同属主持人主导
        "moderator_driven": ("directive", "interject", "mod_intervene",
                             "mod_wrapup", "terminate"),
        "mention": ("mention",),
        "round_robin": ("round_robin",),
        "retry": ("retry",),
    }

    def get_selection_quality(self) -> dict:
        """评估发言选择质量：按主导发言的来源分组统计占比。"""
        rows = query(
            "SELECT selection_method, COUNT(*) as cnt FROM speaker_selection WHERE session_id=? GROUP BY selection_method",
            (self.session_id,))
        methods = {r["selection_method"]: r["cnt"] for r in rows}
        total = sum(methods.values()) or 1
        out = {}
        for group, names in self._METHOD_GROUPS.items():
            out[f"{group}_ratio"] = round(
                sum(methods.get(n, 0) for n in names) / total, 3)
        out["total_selections"] = total
        known = {n for names in self._METHOD_GROUPS.values() for n in names}
        unknown = {k: v for k, v in methods.items() if k not in known}
        if unknown:
            out["unclassified"] = unknown
        return out


class TopicTracker:
    """话题与意图跟踪"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._prev_content = ""
        # B3-1：内存近窗复读分——track_topic 走 async_write 异步落库，
        # check_loop 同步读库永远缺最新一条，窗口判定恒滞后一轮
        self._recent_scores = []

    def track_topic(self, round_num: int, agent_name: str, content: str,
                    detected_topic: str = "", repetition_score: float = 0.0,
                    topic_shift: bool = False):
        """记录话题并计算复读分数"""
        # 简单复读检测：与前一轮内容做 Jaccard 相似度（按词集合，而非字符集合）
        # \u7b2c\u5341\u4e00\u8f6e\u4fee\u590d\uff08P1-7\uff09\uff1a\u4e2d\u6587\u5355\u5b57 token \u8ba9\u6b63\u5e38\u77ed\u53e5\u5929\u7136\u9ad8\u5ea6\u91cd\u5408\uff083/3 \u573a\u8ba8\u8bba\u8bef\u62a5
        # critical\uff09\u2014\u2014\u6539 2-gram\uff1b<30 \u5b57\u7684\u77ed\u6d88\u606f\uff08\u542b\u4e3b\u6301\u4eba\u3010\u8f6c\u4ea4\u3011\u7b49\u6a21\u677f\u8bdd\u672f\uff09\u4e0d\u53c2\u4e0e
        # \u590d\u8bfb\u8ba1\u5206\uff08\u8bb0 0\uff09
        if self._prev_content and content and len(content) >= 30:
            import re
            def _tokens(text):
                t = re.sub(r"\s+", "", text[:2000])
                grams = {t[i:i + 2] for i in range(len(t) - 1)}
                grams |= set(re.findall(r"[A-Za-z0-9_]{2,}", t))
                return grams
            prev_words = _tokens(self._prev_content)
            curr_words = _tokens(content)
            if prev_words:
                jaccard = len(prev_words & curr_words) / len(prev_words | curr_words)
                repetition_score = round(jaccard, 4)

        self._prev_content = content
        self._recent_scores.append(repetition_score)
        if len(self._recent_scores) > 6:
            self._recent_scores.pop(0)

        _checked_write(
            """INSERT INTO topic_log
               (session_id,round_num,detected_topic,topic_shift,repetition_score,timestamp)
               VALUES (?,?,?,?,?,?)""",
            (self.session_id, round_num, detected_topic, 1 if topic_shift else 0,
             repetition_score, time.time()),
            "topic_log"
        )

    def check_loop(self, max_repeat_score: float = 0.9, window: int = 4) -> bool:
        """检测是否陷入死循环（连续多轮高复读分数）

        B3-1 修复：用内存近窗判定（见 __init__ 注释），落库保留用于审计回看。
        第十一轮修复（P1-7）：阈值 0.8→0.9、窗口 3→4（2-gram 化后正常讨论不再必报；
        此前每场讨论都产一条 critical「复读循环」假告警，alerts 表无界增长）。
        """
        recent = self._recent_scores[-window:]
        if len(recent) < window:
            return False
        return all(s > max_repeat_score for s in recent)

    def get_topic_history(self) -> list[dict]:
        return query(
            "SELECT * FROM topic_log WHERE session_id=? ORDER BY id",
            (self.session_id,))
