"""
上游错误文本脱敏 —— 模型厂商的错误响应常把**账号标识与密钥片段**回显在 message 里。

实测落库样本（2026-09-25，source: monitor_data.db）——**以下为合成样例**：
真实标识已于 2026-10-13 移出仓库（修复前曾以完整形态随仓库提交）。需要排查时
请从本机库取实时样本，不要把原值写回代码/文档/测试：
    Kimi 429 : 'Your account org-EXAMPLE0000…<ak-EXAMPLE000…> ...'
    星火 500 : 'AppIdNoAuthError (sid: cha0000000@dx1a000…)'


这些原文经 engine/grouprun.py 的失败路径写进 `alerts.detail` /
`llm_traces.error_msg` / `anomaly_log.detail`。而 diagnostics.py 的诊断包按设计
是「发给别人排查」的，只按**列名**掩码配置里的 api_key 掩不到它们
——不脱敏就等于把 AccessKey 打包送人。

⚠️ 只锚定**已知前缀**（org-/ak-/sk-/sid:），不做「无差别长串掩码」：
告警与 trace 的用途就是排查，把会话 id / trace id 一并毁掉得不偿失。

纯标准库、零依赖、无副作用——engine/ 与根目录模块（diagnostics.py）都能安全导入。
"""
import re

# 顺序无依赖（各模式互不重叠），但保持「具体前缀在前」
_PATTERNS = (
    # 某厂商账号标识：org-<32 hex>
    # F-2 修复：加前置边界 (?<![A-Za-z0-9])——此前无边界会把 "myorg-xxx"
    # 等普通词连尾吃掉（过度脱敏）
    (re.compile(r"(?<![A-Za-z0-9])org-[A-Za-z0-9+/=._-]{6,}", re.I), "org-***"),
    # AccessKey 片段：<ak-EXAMPLE000111>；字符集补 Base64 的 +/=（F-2：
    # 此前缺 +/=，密钥尾部含这些字符时只掩掉一半）
    (re.compile(r"(?<![A-Za-z0-9])ak-[A-Za-z0-9+/=._-]{6,}", re.I), "ak-***"),
    # OpenAI 风格密钥：sk-xxxxxxxx
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9+/=._-]{6,}", re.I), "sk-***"),
    # P1-9：Anthropic 风格密钥 sk-ant-xxx
    (re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9+/=._-]{6,}", re.I), "sk-ant-***"),
    # P1-9：OpenRouter 风格密钥 sk-or-xxx
    (re.compile(r"(?<![A-Za-z0-9])sk-or-[A-Za-z0-9+/=._-]{6,}", re.I), "sk-or-***"),
    # P0-4 修复：新增厂商密钥模式
    # Cohere 风格密钥：cohere-xxxxx-xxx
    (re.compile(r"(?<![A-Za-z0-9])cohere-[A-Za-z0-9+/=._-]{6,}", re.I), "cohere-***"),
    # Mistral 风格密钥：mistral-xxxxx
    (re.compile(r"(?<![A-Za-z0-9])mistral-[A-Za-z0-9+/=._-]{6,}", re.I), "mistral-***"),
    # AI21 风格密钥：AI21-xxxxx
    (re.compile(r"(?<![A-Za-z0-9])AI21-[A-Za-z0-9+/=._-]{6,}", re.I), "AI21-***"),
    # Together AI 风格密钥：together-xxxxx
    (re.compile(r"(?<![A-Za-z0-9])together-[A-Za-z0-9+/=._-]{6,}", re.I), "together-***"),
    # Groq 风格密钥：gsk_xxxxxx
    (re.compile(r"(?<![A-Za-z0-9])gsk_[A-Za-z0-9+/=._-]{6,}", re.I), "gsk_***"),
    # P0-4 修复：新增厂商响应回显模式
    # 某厂商错误响应回显：'Your account xxx...'
    (re.compile(r"Your account [A-Za-z0-9+/=._-]{6,}", re.I), "Your account ***"),
    # API Key 在错误响应中的格式
    (re.compile(r"api[_-]?key\s*[=:]\s*[\"']?[A-Za-z0-9+/=._-]{8,}", re.I), "api_key=***"),
    # 讯飞星火：AppIdNoAuthError (sid: cha0000000@dx1a0000000000000000)
    (re.compile(r"(\bsid[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9@._\-]{6,}", re.I), r"\1***"),
    # P1-9：JWT Token（eyJ 开头）
    (re.compile(r"\beyJ[A-Za-z0-9_.\-]+"), "eyJ***"),
    # P1-9：Bearer token
    (re.compile(r"\bbearer\s+[A-Za-z0-9_.\-]+", re.I), "bearer ***"),
    # P1-9：长 hex/base64 串（64+字符）——可能是密钥或 token
    (re.compile(r"\b[A-Za-z0-9+/]{64,}\b"), "***"),
    # 通用 key=value / "api_key": "..."（含 app_id / access_key / secret / token）
    # 用 \b 锚定，避免把 AppIdNoAuthError 这类**错误名**一起吃掉
    # 2026-10-06 审查修复：关键字与分隔符之间可能夹**闭合引号**（json.dumps /
    # Python dict repr 永远写成 "api_key": "..."）——原模式 `\b\s*[:=]` 匹配不到，
    # 非前缀类密钥（自建 api_key/app_id/token 等）在告警与诊断包里完全不脱敏。
    # 2026-10-06 审查修复：\b 在 "client_secret"/"access_token" 这类**下划线前缀**
    # 名称上失配（_ 是词字符，无边界）→ 改前向否定字符类。
    (re.compile(
        r"((?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?key|app[_-]?key|app[_-]?id|secret|token)"
        r"[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9+/=._\-]{8,}", re.I), r"\1***"),
    # 激活码（XXXX-XXXX-XXXX-XXXX 四段大写字母数字）本身就是产品密钥——
    # 历史遗留的授权/打包数据可能散落在审计日志等文本列，按内容模式统一掩掉。
    (re.compile(r"\b[A-Z0-9]{4}(?:-[A-Z0-9]{4}){3}\b"), "XXXX-****-****-****"),
)


def scrub_credentials(text) -> str:
    """抹掉文本里的账号标识/密钥片段。

    非字符串输入原样返回（调用点常直接吃 `str(err)`，不该因类型崩）。
    """
    if not isinstance(text, str) or not text:
        return text
    out = text
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    return out
