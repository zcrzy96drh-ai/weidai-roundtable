"""
监控 Agent 包装器 — 透明注入监控到 AutoGen Agent
用法:
    from monitor import MonitoredSession
    with MonitoredSession("my_session") as mon:
        # mon.assistant_agent(...) / mon.user_proxy(...)
        # 所有对话自动记录到监控数据库
"""
import functools
import threading
import time
import uuid
from typing import Optional
from autogen import AssistantAgent, UserProxyAgent, ConversableAgent

from .db import init_db, async_write, query, sync_write
from .message_tracker import MessageTracker, SpeakerSelector, TopicTracker
from engine.identities import storage_name  # N6：落库匿名（anonymize_storage）
from .cost_tracker import CostTracker
from .latency_tracker import LatencyTracker
from .llm_tracer import LLMTracer
from .health_checker import HealthChecker
from .safety_guard import SafetyGuard, AnomalyDetector
from .alert_manager import AlertManager


class MonitoredSession:
    """
    监控会话 — 一站式注入所有监控能力

    用法:
        mon = MonitoredSession("my_task", backend="your-model-id")
        assistant = mon.wrap_assistant("coder", system_message="...")
        user = mon.wrap_user_proxy("user")
        user.initiate_chat(assistant, message="...")
        print(mon.summary())
    """

    def __init__(self, name: str = "", backend: str = None, session_id: str = None):
        self.name = name or f"session_{uuid.uuid4().hex[:8]}"
        self.session_id = session_id or uuid.uuid4().hex[:16]
        # 防御：sid 必须 16 位 hex（与 auth.require_valid_sid 一致）——
        # 非法格式曾造成测试会话污染生产库且无法经 API 删除（400）
        import re as _re
        if not _re.fullmatch(r"[0-9a-f]{16}", self.session_id):
            raise ValueError(f"非法会话 ID（须 16 位 hex）: {self.session_id!r}")
        self.backend = backend or "unknown"
        self._started = time.time()
        self._round = 0
        self._message_count = 0
        self._lock = threading.Lock()  # P1-high：保护轮次与消息计数
        self._last_err_check = 0.0     # 2026-10-06 复核：错误率检查节流时间戳

        # 初始化所有子系统
        init_db()
        self.messages = MessageTracker(self.session_id)
        self.selector = SpeakerSelector(self.session_id)
        self.topics = TopicTracker(self.session_id)
        self.cost = CostTracker(self.session_id)
        self.latency = LatencyTracker(self.session_id)
        self.llm = LLMTracer(self.session_id)
        self.alerts = AlertManager()
        self.safety = SafetyGuard(self.session_id, alerts=self.alerts)
        self.anomaly = AnomalyDetector(self.session_id)
        self.health = HealthChecker()

        # 注册会话（重启后恢复已有会话时幂等：冲突则置回 active 并更新名称）
        # 第十一轮修复（P1-3）：改同步写——此前 async_write 遇瞬时 DB 锁会静默丢弃，
        # 产生「幽灵会话」（消息在、列表不可见、无法 UI 清理）；失败直接抛出，
        # 由调用方转 503（宁可建不出来，也不留半截会话）
        if not sync_write(
            """INSERT INTO sessions (id,name,backend,created_at,status)
               VALUES (?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET status='active', name=excluded.name""",
            (self.session_id, self.name, storage_name(self.backend), self._started,
             "active")
        ):
            raise RuntimeError("会话登记失败（存储暂不可用，请稍后重试）")

        # 审计日志
        self._audit("session_created", f"创建会话 {self.name}")

    def _audit(self, action: str, detail: str = "", target: str = ""):
        async_write(
            "INSERT INTO audit_log (action,target,detail,timestamp) VALUES (?,?,?,?)",
            (action, target or self.session_id, detail, time.time()))

    def new_round(self):
        # P1-high：_round 跨线程累加需要互斥
        with self._lock:
            self._round += 1
        self.messages.new_round()

    # ===== Agent 包装 =====

    def wrap_assistant(self, name: str, system_message: str = "",
                       llm_config: dict = None, **kwargs) -> AssistantAgent:
        """创建带监控的 AssistantAgent"""
        self.health.register_agent(name, self.session_id)

        # 2026-10-06 复核：删除「<!--MONITOR:token_est=N-->」系统提示注入——
        # 全仓无任何解析方（装饰性指令白占 prompt 预算，还可能诱导模型输出伪标记）。
        agent = AssistantAgent(
            name=name,
            system_message=system_message,
            llm_config=llm_config,
            **kwargs,
        )
        return self._instrument_agent(agent)

    def wrap_user_proxy(self, name: str = "user", **kwargs) -> UserProxyAgent:
        """创建带监控的 UserProxyAgent"""
        self.health.register_agent(name, self.session_id)
        agent = UserProxyAgent(
            name=name,
            human_input_mode=kwargs.pop("human_input_mode", "NEVER"),
            code_execution_config=kwargs.pop("code_execution_config", False),
            **kwargs,
        )
        return self._instrument_agent(agent)

    def _run_post_reply_checks(self, agent_name: str, content: str):
        """P1-high：在 Agent 实际生成回复后执行安全/异常/话题/死循环/token 检查。"""
        try:
            # 安全检测
            safety_hits = self.safety.check_content(agent_name, content)
            if any(h["level"] == "high" for h in safety_hits):
                # 2026-10-13（P1-34）：带上 session_id——去重键含会话后，其它会话的
                # 同类安全告警不会再被本会话的 600s 窗口压制
                self.alerts.alert("safety_violation", "warning",
                                  f"内容安全告警: {agent_name}",
                                  f"检测到 {len(safety_hits)} 个风险项",
                                  source="safety_guard",
                                  session_id=self.session_id)

            # 异常检测
            self.anomaly.check_agent_output(agent_name, content)

            # 话题跟踪
            self.topics.track_topic(self._round, agent_name, content)

            # 死循环检测（同步 query()）
            if self.topics.check_loop():
                self.alerts.alert("conversation_loop", "critical",
                                  f"对话陷入死循环!", f"轮次 {self._round}",
                                  source="topic_tracker",
                                  session_id=self.session_id)  # 2026-10-13（P1-34）同上

            # 成本检查（审计复核#23：token 总量阈值，见 config.constants）
            from config.constants import TOKEN_THRESHOLD_PER_SESSION
            self.alerts.check_cost_threshold(self.session_id,
                                             max_tokens=TOKEN_THRESHOLD_PER_SESSION)
        except Exception as e:
            # 监控失败绝不中断对话主链路
            print(f"[Monitor] post_reply 监控副作用异常（已忽略）: {str(e)[:120]}")

    def _instrument_agent(self, agent: ConversableAgent):
        """包装 Agent，注入生成后监控钩子（只做监控副作用，不接管回复）。

        P1-high：此前的 register_reply 钩子运行在所有回复函数之前，拿到的是
        messages[-1]（输入），并非 Agent 实际生成的输出。现改为包装
        generate_reply，在真实回复返回后再做安全/异常/话题/死循环检测。
        """
        agent_name = agent.name if hasattr(agent, 'name') else str(agent)
        self.health.register_agent(agent_name, self.session_id)

        orig_generate = agent.generate_reply

        @functools.wraps(orig_generate)
        def monitored_generate(messages=None, sender=None, **kwargs):
            reply = orig_generate(messages, sender, **kwargs)
            # 仅在确实生成了回复时计数并执行监控副作用
            if reply:
                content = str(reply.get("content", "") if isinstance(reply, dict) else reply)
                with self._lock:
                    self._message_count += 1
                self._run_post_reply_checks(agent_name, content)
            return reply

        agent.generate_reply = monitored_generate

        # 保存监控会话引用供外部手动调用
        agent._mon_session = self

        return agent

    def record_llm_call(self, agent_name: str, prompt_length: int,
                        system_prompt_length: int = 0, model: str = "",
                        temperature: float = 0, retry_count: int = 0,
                        latency_ms: float = 0, success: bool = True,
                        error_msg: str = "", input_tokens: int = 0,
                        output_tokens: int = 0):
        """手动记录一次 LLM 调用（推荐在 Agent reply 后调用）"""
        self.llm.trace(
            agent_name=agent_name,
            model=model or self.backend,
            prompt_length=prompt_length,
            system_prompt_length=system_prompt_length,
            temperature=temperature,
            retry_count=retry_count,
            latency_ms=latency_ms,
            status="success" if success else "error",
            error_msg=error_msg,
        )
        if input_tokens or output_tokens:
            self.cost.record_tokens(agent_name, input_tokens, output_tokens, model)

        # API 状态
        self.health.record_api_call(
            backend=self.backend,
            success=success,
            latency_ms=latency_ms,
            error_type="timeout" if "timeout" in (error_msg or "").lower() else
                        "rate_limit" if "429" in (error_msg or "") else "",
        )

        # 错误率检查（2026-10-06 复核：加 30s 节流——原每次 LLM 调用都全量聚合
        # 本会话 traces（GROUP BY），单会话累计 O(n²)；错误率是趋势指标，
        # 且告警本体去重窗口 600s，30s 粒度足够）
        now = time.time()
        if now - self._last_err_check >= 30.0:
            self._last_err_check = now
            err_sum = self.llm.get_error_summary()
            self.alerts.check_error_spike(err_sum["error_rate"], session_id=self.session_id)

    def record_message(self, agent_name: str, role: str, content: str,
                       input_tokens: int = 0, output_tokens: int = 0,
                       llm_latency_ms: float = 0, round_num: int = 0,
                       display_name: str = "", skills: list = None,
                       total_latency_ms: float = 0) -> str:
        """记录一条消息（round_num 显式指定轮次，默认跟随内部计数器）；返回消息 ID。

        display_name：展示用显示名（B1-2，回放不泄露底层身份）——
        必须透传给 MessageTracker.record_message，否则 grouprun 的调用抛 TypeError。
        skills：2026-09-26 P2-3 技能徽标落库（第三轮复审 P0：本转发层漏透传，
        groupchat_run 传 skills= 即 TypeError → 成员消息全线不落库）。
        total_latency_ms：2026-10-13（P1-40）新增——此前本层把 llm_latency_ms 复制给
        total_latency_ms，两列恒等（按总耗时做的分析全错）。缺省时回落 llm_latency_ms，
        与旧行为一致；调用方拿到端到端耗时应显式传。
        """
        # 2026-10-06 复核：轮次透传改为 MessageTracker.record_message(round_num=)
        # 形参——此前改写 _round 私有状态再回滚（E-4）且整段调用复制两份防漂移
        # 2026-10-13（P1-40）：缺省（=0）才回落 llm_latency_ms，显式传值原样透传
        _total_ms = total_latency_ms if total_latency_ms else llm_latency_ms
        return self.messages.record_message(
            agent_name=agent_name, role=role, content=content,
            input_tokens=input_tokens, output_tokens=output_tokens,
            llm_latency_ms=llm_latency_ms,
            total_latency_ms=_total_ms,
            display_name=display_name,
            skills=skills,
            round_num=round_num,
        )

    # ===== 查询接口 =====

    def summary(self) -> dict:
        """生成会话综合摘要"""
        cost = self.cost.get_session_cost()
        speakers = self.messages.get_speaker_stats()
        silence = self.messages.detect_silence_dominance()
        topic_hist = self.topics.get_topic_history()
        anomaly = self.anomaly.get_anomaly_summary()
        api_status = self.health.get_api_status()

        # L-3 修复：_message_count 只在 _instrument_agent 的 reply 钩子里递增，
        # 而生产路径（engine/grouprun）不走该钩子，计数恒为 0——
        # 以 messages 表为权威统计，无行时回退内部计数
        try:
            rows = query(
                "SELECT COUNT(*) as c, COALESCE(MAX(round_num),0) as r "
                "FROM messages WHERE session_id=?", (self.session_id,))
            total_messages = rows[0]["c"] if rows else self._message_count
            total_rounds = rows[0]["r"] if rows else self._round
        except Exception:
            total_messages, total_rounds = self._message_count, self._round

        return {
            "session_id": self.session_id,
            "name": self.name,
            "duration_seconds": round(time.time() - self._started, 1),
            "total_rounds": total_rounds,
            "total_messages": total_messages,
            "cost": cost,
            "speaker_stats": speakers,
            "silence_dominance": silence,
            "topic_tracking": {
                "total_topic_logs": len(topic_hist),
                "loop_detected": self.topics.check_loop(),
            },
            "anomalies": anomaly,
            "api_status": api_status,
            "active_alerts": self.alerts.get_active_alerts(),
        }

    def close(self):
        """结束会话。

        2026-10-06 复核：状态更新改 sync_write——status='ended' 是用户可见元数据
        （会话列表/知识库需要写后立即可读）。调用纪律不变：删除路径
        （chat.end_session）不得调用本方法（会把 'deleted' 覆盖回 'ended'）。
        """
        sync_write(
            "UPDATE sessions SET ended_at=?, status='ended' WHERE id=?",
            (time.time(), self.session_id))
        self._audit("session_ended", f"会话结束，共 {self._message_count} 条消息")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
