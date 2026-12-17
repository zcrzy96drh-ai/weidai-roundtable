"""
分级告警系统 — 支持 Webhook / 钉钉 / 飞书 / 邮件 通知渠道
"""
import json
import os
import threading
import time
import uuid
import urllib.request
from typing import Optional
from urllib.parse import urlparse
import ipaddress
from .db import async_write, query
from config.constants import TOKEN_THRESHOLD_PER_SESSION  # 2026-10-06 复核：阈值单一来源

# 模块级去重窗口：同一 (code, title) 在窗口内只落库/通知一次——
# conversation_loop 等每消息触发的告警若不节流，alerts 表无界膨胀 +
# 每 critical 一条通知线程（4 渠道 × 5s urlopen）造成线程/出站风暴（审计复核第二轮）
_DEDUP_WINDOW = 600.0
_alert_dedup: dict[str, float] = {}
_dedup_lock = threading.Lock()

# 限制并发通知线程数，避免告警风暴
_MAX_NOTIFY_THREADS = 10
_notify_threads: set = set()
_notify_threads_lock = threading.Lock()

# §六：token 阈值检查结果缓存（每消息调用，全表 SUM 每 300s 至多一次）
_cost_check_cache: dict = {}


def _assert_not_internal_url(url: str) -> None:
    """SSRF 防护——禁止访问内网 IP/链路本地/元数据地址。
    允许 loopback（127.0.0.1 / ::1 / localhost），因为本产品为单机本机部署。
    """
    try:
        hostname = (urlparse(url).hostname or "").lower()
    except Exception:
        raise ValueError("Webhook URL 格式无效")
    if not hostname:
        return
    if hostname == "testserver":
        return
    if hostname in ("127.0.0.1", "::1", "localhost"):
        return
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if addr.is_private or addr.is_link_local or addr.is_reserved:
        raise ValueError("Webhook URL 不允许指向内网/链路本地/元数据地址")


class AlertManager:
    """告警管理"""

    LEVELS = ("info", "warning", "critical")

    def __init__(self, webhook_url: str = None, dingtalk_url: str = None,
                 feishu_url: str = None, email_to: str = None):
        # 告警渠道接线（2026-09-26 拍板：只接通用 webhook，env 键 ALERT_WEBHOOK_URL；
        # 钉钉/飞书/邮件暂不接，维持零配置，勿再排查）
        self._webhooks = {
            "generic": (webhook_url if webhook_url is not None
                        else os.getenv("ALERT_WEBHOOK_URL", "")).strip(),
            "dingtalk": dingtalk_url,
            "feishu": feishu_url,
        }
        self._email_to = email_to

    def alert(self, alert_type: str, level: str, title: str, detail: str = "",
              source: str = "monitor", notify: bool = True, code: str = "GEN",
              dedup_key: str = None, session_id: str = ""):
        """创建告警并可选推送通知（code：告警代码，见 docs/ALERTS.md 清单）

        去重：同一 dedup_key（默认 code|session_id|title）在 _DEDUP_WINDOW 窗口内
        只落库/通知一次，命中时返回 None（不重复插行、不重复发通知）。

        2026-10-13（P1-34）：默认去重键补 session_id——此前只有 code|title，而生产
        title 只含品牌/模型名，A 会话告警后 10 分钟内 B 会话
        同后端的失败告警被静默压制（不落库、不通知）。不传 session_id 时键里留空段，
        等价于旧的「全局同键压制」行为，现有调用方无需改动。
        """
        if level not in self.LEVELS:
            level = "warning"

        dk = dedup_key or f"{code}|{session_id}|{title}"
        now = time.time()
        with _dedup_lock:
            last = _alert_dedup.get(dk)
            if last is not None and now - last < _DEDUP_WINDOW:
                return None
            _alert_dedup[dk] = now
            if len(_alert_dedup) > 500:  # 防字典无限增长（粗粒度整体清空）
                _alert_dedup.clear()
                _alert_dedup[dk] = now

        alert_id = str(uuid.uuid4())[:12]
        ts = time.time()

        if not async_write(
            """INSERT INTO alerts (id,alert_code,alert_type,level,title,detail,source,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (alert_id, code, alert_type, level, title, detail, source, ts)
        ):
            print(f"[Alert] 告警落库失败（队列满）: {code} {title}")
            # E-2 修复：入队失败回滚去重键——此前键已写入、告警没落库，
            # 600s 窗口内同键告警被持续抑制 = 告警永久丢失
            with _dedup_lock:
                _alert_dedup.pop(dk, None)
            return None

        if notify and level == "critical":
            self._send_notification(level, title, detail)

        return alert_id

    def check_cost_threshold(self, session_id: str,
                             max_tokens: int = TOKEN_THRESHOLD_PER_SESSION) -> Optional[str]:
        """单会话 token 总量阈值告警。

        审计复核#23：成本恒 0（按需求删除计费）导致原成本告警为死功能——
        按用户选定方案改为 token 总量阈值（默认 200 万 tokens/会话）。

        §六：调用点在每条消息后（monitored_agent._run_post_reply_checks），
        全表 SUM 每消息一次是无效重复——加 300s 结果缓存节流。
        """
        now = time.time()
        cached = _cost_check_cache.get(session_id)
        if cached and now - cached[0] < 300.0:
            return cached[1]
        rows = query(
            "SELECT SUM(input_tokens+output_tokens) as total FROM token_usage WHERE session_id=?",
            (session_id,))
        total = rows[0]["total"] if rows and rows[0]["total"] else 0
        # P1-high：达到阈值即告警（原 > 导致恰好等于阈值时漏报）
        result = None
        if total >= max_tokens:
            result = self.alert(
                "token_threshold", "warning",
                f"会话 Token 超阈值: {total:,} (阈值 {max_tokens:,})",
                f"会话 {session_id} 累计 {total:,} tokens，超过阈值 {max_tokens:,}",
                source="cost_tracker",
                code="COST_THRESHOLD",
                dedup_key=f"COST_THRESHOLD|{session_id}|{max_tokens}"
            )
        _cost_check_cache[session_id] = (now, result)
        # 缓存条目防增长：粗粒度整体清空（与 _alert_dedup 同款）
        if len(_cost_check_cache) > 500:
            _cost_check_cache.clear()
        return result

    def check_error_spike(self, error_rate: float, threshold: float = 0.2,
                          session_id: str = "") -> Optional[str]:
        """错误率突增告警"""
        # P1-high：达到阈值即告警，并使用稳定去重键
        if error_rate >= threshold:
            return self.alert(
                "error_spike", "critical",
                f"错误率突增: {error_rate*100:.1f}%",
                f"当前错误率 {error_rate*100:.1f}% 超过阈值 {threshold*100:.1f}%",
                source="llm_tracer",
                code="ERROR_SPIKE",
                dedup_key=f"ERROR_SPIKE|{session_id}|{threshold}"
            )
        return None

    def check_agent_oos(self, agent_name: str, timeout_seconds: float = 300,
                        session_id: str = "") -> Optional[str]:
        """Agent 失联告警

        2026-10-13（P1-34/P1-35）：补 session_id——同名 Agent 在多个会话里失联时，
        不带 session 的默认去重键会把后续会话的失联告警一并压制；本函数原先零调用，
        现由 monitor.watchdog 按 (agent_name, session_id) 逐个调用。
        """
        return self.alert(
            "agent_oos", "critical",
            f"Agent 失联: {agent_name}",
            f"{agent_name} 超过 {timeout_seconds}s 无响应"
            + (f"（会话 {session_id}）" if session_id else ""),
            source="health_checker",
            dedup_key=f"AGENT_OOS|{session_id}|{agent_name}",
            session_id=session_id,
        )

    def get_active_alerts(self, limit: int = 200) -> list[dict]:
        """2026-10-06 复核：加界（最多 200 条）——此前无 LIMIT，告警若因去重键
        膨胀卡片式列表会整表返回；调用方（会话总结）只需近期条目。"""
        return query("SELECT * FROM alerts WHERE is_resolved=0 "
                     "ORDER BY created_at DESC LIMIT ?", (max(1, int(limit)),))

    def resolve_alert(self, alert_id: str):
        if not async_write(
            "UPDATE alerts SET is_resolved=1, resolved_at=? WHERE id=?",
            (time.time(), alert_id)):
            print(f"[Alert] 告警解除落库失败（队列满）: {alert_id}")

    # ===== 通知渠道 =====

    def _send_notification(self, level: str, title: str, detail: str):
        """发送通知到配置的渠道。

        审计修复#15：通知发送移到后台线程——同步 urlopen(timeout=5)
        不得阻塞群聊线程（alert 可能从消息热路径调用）。
        """
        import threading
        payload = json.dumps({
            "level": level,
            "title": title,
            "detail": detail,
            "timestamp": time.time(),
        }, ensure_ascii=False).encode("utf-8")

        def _run():
            try:
                for channel, url in self._webhooks.items():
                    if not url:
                        continue
                    try:
                        if channel == "dingtalk":
                            self._send_dingtalk(url, title, detail)
                        elif channel == "feishu":
                            self._send_feishu(url, title, detail)
                        else:
                            self._send_generic(url, payload)
                    except Exception as e:
                        print(f"[Alert] 通知 {channel} 失败: {e}")
            finally:
                with _notify_threads_lock:
                    _notify_threads.discard(thread)

        with _notify_threads_lock:
            if len(_notify_threads) >= _MAX_NOTIFY_THREADS:
                print(f"[Alert] 并发通知线程数达到上限 {_MAX_NOTIFY_THREADS}，本次通知跳过")
                return
            thread = threading.Thread(target=_run, daemon=True)
            _notify_threads.add(thread)
        thread.start()

    def _send_generic(self, url: str, payload: bytes):
        _assert_not_internal_url(url)  # P1-5: SSRF 防护
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)

    def _send_dingtalk(self, url: str, title: str, detail: str):
        _assert_not_internal_url(url)  # P1-5: SSRF 防护
        payload = json.dumps({
            "msgtype": "text",
            "text": {"content": f"🔔 {title}\n{detail}"}
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)

    def _send_feishu(self, url: str, title: str, detail: str):
        _assert_not_internal_url(url)  # P1-5: SSRF 防护
        payload = json.dumps({
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": detail}}]
            }
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)
