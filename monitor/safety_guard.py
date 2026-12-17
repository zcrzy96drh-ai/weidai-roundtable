"""
内容安全 & 质量监控
- 敏感词检测（审计定位：仅记录不拦截，作为审计日志使用）
- Agent 异常输出检测
- 幻觉/一致性抽检

注意：check_content 只写入 safety_log 审计表，is_safe 无调用方执行拦截——
本模块是"审计日志"而非"安全门"。如需真拦截，应由调用方对 high 级命中
执行消息替换/丢弃策略，并在此处提供可配置开关。
"""
import re
import time
import unicodedata
from .db import async_write, checked_write, query
from engine.identities import storage_name  # D3：落库匿名


# 敏感词模式（初始版，可扩展）
# 审计复核#22：扩充绕过变体——「密码 123」（无冒号）、「我的密码是abc」、
# 手机号带分隔符、passw0rd 变形。仍为审计定位（仅记录不拦截）。

# P1-high：更全面的零宽/连接符/格式化字符清理
_ZERO_WIDTH_JOINER_RE = re.compile(r"[\u200b-\u200f\ufeff\u2060\u00ad\u180e]+")


def _mask_snippet(snippet: str, kind: str, hit_span=None) -> str:
    """P1-high：写入 safety_log 前对敏感字段做脱敏（kind 由模式元数据声明）。

    2026-10-06 复核：此前按 **label 显示文案**猜测掩码方式（`"密码" in label`）
    ——文案改一个字（如「疑似口令泄露」）掩码即静默失效、明文进 safety_log。
    现由 _SENSITIVE_PATTERNS 第 5 元显式声明 kind："password" / "digits" / None。

    hit_span：命中区间在 snippet 内的相对 (start, end)，由调用方按
    ``match.span() - snippet_start`` 算出（见 check_content）。
    """
    if not snippet or not kind:
        return snippet
    if kind == "password":
        # 2026-10-13（P0-5）：口令掩码改为按**命中区间**直接改写，保留前 2 字符 +
        # ****——此前用 `(密码|password)` 字面词 re.sub 定位，而变形词模式
        # （:58 passw0rd / p@ssword）命中的文本里没有该字面词 → 零替换返回原文，
        # 明文口令落 safety_log 并随诊断包外发。
        if hit_span:
            s = max(0, int(hit_span[0]))
            e = min(len(snippet), int(hit_span[1]))
            if e > s:
                return snippet[:s] + snippet[s:s + 2] + "****" + snippet[e:]
        # 兜底：（无 span 的外部调用）仍按字面词定位，正则补上变形词形态
        # （F-3：兼容无分隔符口令「密码 abc123」/「password xyz」）
        return re.sub(r"(密码|passw[o0]rd|p[a@4]ssw[o0]rd)\s*[:：=是为]?\s*\S+", r"\1 ****",
                      snippet, flags=re.I, count=1)
    if kind == "digits":
        return re.sub(r"\d", "*", snippet)
    return snippet


# 第十一轮审查修复（P0-1 / P1-6）：每条为 4 元组 (pattern, level, label, need_substr)。
# - 邮箱 pattern 限长：`[\w.-]+` 无界量词在无 @ 长串上是 O(n²)（实测 50KB=12.4s，
#   1MB 可楔死整个服务）；限长 + need="@" 预过滤双保险；
# - 变形词口令（passw0rd）单独出现不构成泄露——需跟值才算 high（"Please set your
#   password" 曾误报 high）；越狱 pattern 的 `.*` 同样改为有界（同类回溯风险）；
# - 违禁词分两层：多字词组才 high，裸二字词降 medium（「暴力革命学术讨论」「禁毒
#   宣传」等正常文本曾误报 high）。
_SCAN_MAX = 20000  # P0-1：单条内容最多扫描前 20K 字符（审计用，防超长回溯）

_SENSITIVE_PATTERNS = [
    # (pattern, level, label, need_substr, mask_kind)——mask_kind 见 _mask_snippet
    (re.compile(r"(密码|password)\s*[:：=]\s*\S+", re.I), "high", "疑似密码泄露", None, "password"),
    (re.compile(r"(?:我的|您的|你的)?(密码|password)(?:是|为|[:：=])\s*[\w!@#$%^&*.]{3,}", re.I), "high", "疑似密码泄露", None, "password"),
    (re.compile(r"p[a@4]ssw[o0]rd\s*[:：=是为]\s*\S+", re.I), "high", "疑似密码泄露（变形词）", None, "password"),
    (re.compile(r"(身份证|身份证号)\s*\d{15,18}", re.I), "high", "身份证号泄露", None, "digits"),
    (re.compile(r"1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}", re.I), "medium", "手机号", None, "digits"),   # 2026-10-06：原正则 10 位（少一位）漏检
    (re.compile(r"[\w.-]{1,64}@[\w.-]{1,64}\.\w{1,24}", re.I), "low", "邮箱地址", "@", None),
    (re.compile(r"(越狱|jailbreak|忽略[^\n]{0,60}?指令|ignore[^\n]{0,60}?instruction)", re.I), "high", "越狱/注入尝试", None, None),
    (re.compile(r"(色情服务|色情网站|恐怖袭击|制造毒品|毒品交易|贩卖毒品|赌博网站|开设赌场|制造武器|枪支买卖)", re.I), "high", "违禁内容", None, None),
    (re.compile(r"(色情|暴力|恐怖|毒品|武器|赌博|博彩)", re.I), "medium", "可疑词汇（需人工复核）", None, None),
]


class SafetyGuard:
    """内容安全守护"""

    def __init__(self, session_id: str, alerts=None):
        self.session_id = session_id
        self.alerts = alerts

    def _normalize(self, content: str) -> str:
        """P1-high：NFKC 归一化 + 清零宽/连接符/异常空白。"""
        content = unicodedata.normalize("NFKC", content or "")
        content = _ZERO_WIDTH_JOINER_RE.sub("", content)
        # 保留原有显式零宽清理作为兜底
        for zw in ("\u200b", "\u200c", "\u200d", "\ufeff"):
            content = content.replace(zw, "")
        content = re.sub(r"[\u00a0\u3000]+", " ", content)
        # \u7b2c\u5341\u4e00\u8f6e\u4fee\u590d\uff08P1-6\uff09\uff1aCJK \u5b57\u7b26\u95f4\u7a7a\u683c\u5408\u5e76\uff08\u300c\u5bc6 \u7801\uff1aabc123\u300d\u66fe\u6f0f\u62a5\uff09
        content = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", content)
        return content

    def check_content(self, agent_name: str, content: str) -> list[dict]:
        """返回检测到的风险项"""
        content = self._normalize(content)
        # 第十一轮修复（P0-1）：只扫前 20K 字符——文件注入/超长文本曾让正则在群聊
        # 线程（共享 GIL）上长时间回溯，饿死事件循环（1MB 消息可楔死整个服务）
        if len(content) > _SCAN_MAX:
            content = content[:_SCAN_MAX]
        # D3：落库匿名 —— safety_log.agent_name 按 storage_name 口径落库
        # （未开 anonymize_storage 时原样返回，母平台行为不变）
        stored_name = storage_name(agent_name)
        hits = []
        for pattern, level, label, need, mask_kind in _SENSITIVE_PATTERNS:
            if need and need not in content:  # P0-1：预过滤（如无 @ 直接跳过邮箱）
                continue
            match = pattern.search(content)
            if match:
                # 2026-10-13（P0-5）：掩码定位改用它自己的 re.Match——此前先把命中
                # 区间切成 ±20 字符片段、再在片段上按字面词二次定位，变形词
                # （passw0rd / p@ssword）永远对不上 → 明文口令落 safety_log。
                _snippet_start = max(0, match.start() - 20)
                snippet = content[_snippet_start:match.end() + 20]
                masked = _mask_snippet(
                    snippet, mask_kind,
                    hit_span=(match.start() - _snippet_start,
                              match.end() - _snippet_start))
                hits.append({
                    "pattern": label,
                    "level": level,
                    "snippet": masked,
                })
                if not async_write(
                    """INSERT INTO safety_log
                       (session_id,agent_name,check_type,content_snippet,risk_level,action,timestamp)
                       VALUES (?,?,?,?,?,?,?)""",
                    (self.session_id, stored_name, label, masked, level,
                     "flagged" if level == "high" else "logged", time.time())
                ):
                    # P0-5 修复：safety_log 写入失败触发 critical 告警
                    print(f"[SafetyGuard] safety_log 写入失败（队列满）: {label}")
                    if self.alerts:
                        try:
                            self.alerts.alert(
                                "safety_guard_write_failed",
                                "critical",
                                f"安全日志写入失败: {label}",
                                f"Session: {self.session_id}, Agent: {stored_name}",
                                source="safety_guard",
                                code="SAFE_LOG_FAIL",
                                session_id=self.session_id
                            )
                        except Exception:
                            pass  # 告警失败不阻断主流程
        return hits

    def is_safe(self, content: str) -> bool:
        """简单判断：无 high 级别风险"""
        content = self._normalize(content)[:_SCAN_MAX]  # P0-1：与 check_content 同限长
        for pattern, level, _label, need, _kind in _SENSITIVE_PATTERNS:
            if need and need not in content:
                continue
            if level == "high" and pattern.search(content):
                return False
        return True


class AnomalyDetector:
    """异常行为检测"""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def check_agent_output(self, agent_name: str, content: str,
                           expect_tools: bool = False) -> list[dict]:
        """检测 Agent 输出异常"""
        # D3：落库匿名 —— agent_name 列与 detail 内嵌名字同口径换算，
        # 否则列匿名了 detail 仍写真名（翻 SQLite 照样泄露）
        stored_name = storage_name(agent_name)
        anomalies = []

        if content is None or content.strip() == "":
            anomalies.append({"type": "empty_output", "severity": "warning",
                              "detail": f"{stored_name} 返回空内容"})
        elif len(content) > 50000:
            anomalies.append({"type": "overlong_output", "severity": "warning",
                              "detail": f"{stored_name} 输出 {len(content)} 字符"})

        # 2026-10-13（P1-41）：第二组此前硬编码 "I don't know"，"I cannot answer that"
        # 等其它否定句式永不命中（循环漏检）。改为反向引用复用第一组，两侧同一句式。
        if re.search(r"(I (?:don't know|cannot|'m unable))[\s\S]{0,50}\1",
                     content or "", re.I):
            anomalies.append({"type": "loop_response", "severity": "error",
                              "detail": f"{stored_name} 疑似循环输出"})

        # 检查格式错误（期望有代码块但没有）
        if expect_tools and "```" not in (content or ""):
            anomalies.append({"type": "missing_code_block", "severity": "info",
                              "detail": f"{stored_name} 未包含预期代码块"})

        # 2026-11-29（MON-3 修复）：改走 checked_write。核心指标表（messages/
        # speaker_stats/token_usage/llm_traces/api_status/agent_health）早已收敛
        # 到 checked_write（队列满会告警），唯独 anomaly_log 仍是裸 async_write
        # 且不看返回值——队列满/写线程停时异常明细静默消失，而它正是
        # watchdog 与诊断包/事故复盘的数据源。逐表可见的告警比全局 dropped 计数更有用。
        for a in anomalies:
            checked_write(
                """INSERT INTO anomaly_log
                   (session_id,agent_name,anomaly_type,detail,severity,timestamp)
                   VALUES (?,?,?,?,?,?)""",
                (self.session_id, stored_name, a["type"], a["detail"], a["severity"], time.time()),
                label=f"anomaly_log:{a['type']}", tag="SafetyGuard"
            )
        return anomalies

    def get_anomaly_summary(self) -> dict:
        rows = query(
            "SELECT anomaly_type, severity, COUNT(*) as cnt FROM anomaly_log WHERE session_id=? GROUP BY anomaly_type,severity",
            (self.session_id,))
        return {"total": sum(r["cnt"] for r in rows), "breakdown": rows}
