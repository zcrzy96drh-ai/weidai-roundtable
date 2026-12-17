"""
群聊引擎辅助模块 — 事件驱动消息流 / 任务标记解析 / 任务拆解 Planner
（从 server.py 抽出，避免 server.py 过度膨胀；无 LLM 调用，纯工具）
"""
import hashlib
import json
import logging
import re
import time
from typing import Any, Callable, Optional

_logger = logging.getLogger(__name__)

# 审计修复#25：常量收敛——协议串/超时/重试单一来源（config/constants.py）
from redact import scrub_credentials  # C-4：回灌 LLM 的错误文本脱敏
from config.constants import (FAIL_PREFIX, MARKER_PASS, MARKER_DISCUSS_END,
                              MARKER_TASK, RETRY_BACKOFF,
                              STREAM_TIMEOUT, PLANNER_MAX_TOKENS,
                              PRUNE_MAX_MESSAGES, PRUNE_MAX_TOKENS, STREAM_RESET,
                              FORWARD_BOUNDARY,
                              SEMANTIC_SPEAKERS)  # N5 语义字：单一来源（2026-10-06
                                                  # 复核收敛；本名保留 re-export）
from engine.identities import estimate_tokens


# ===== 事件驱动消息列表 =====

class MessageList(list):
    """append 时触发回调的消息列表（在群聊线程内执行回调）。

    ag2 的 GroupChat.append 在 list.append 之前已完成 name/content 定稿，
    且 reset()/clear_agents_history 只 clear/extend 同一对象，子类安全存活。
    """

    def __init__(self, on_append: Optional[Callable[[dict], None]] = None):
        super().__init__()
        self._on_append = on_append

    def append(self, item):
        super().append(item)
        if self._on_append:
            try:
                self._on_append(item)
            except Exception:
                # 回调位于群聊热路径，任何异常都不得中断群聊 —— 但**必须留下痕迹**：
                # 原先这里 `except Exception: pass` 把异常全吞了，表现是「消息凭空消失、
                # 不落库、不推送、无任何日志」，排查成本极高（批次六 Skill 调用就踩了这个坑）。
                # `_on_message` 内部已按子系统各自 try/except，能落到这里的都是真 bug。
                import traceback
                traceback.print_exc()


def threadsafe_emit(loop, fn, *args):
    """把群聊线程内的事件安全桥接到 asyncio 事件循环（call_soon_threadsafe）"""
    try:
        loop.call_soon_threadsafe(fn, *args)
    except RuntimeError:
        pass  # 事件循环已关闭，静默丢弃


# ===== 任务标记解析 =====

TASK_MARKER_RE = re.compile(
    MARKER_TASK.replace("{tid}", r"(?P<tid>\d+)").replace("{status}", r"(?P<status>完成|失败|进行中)"))
TASK_STATUS_MAP = {"完成": "done", "失败": "failed", "进行中": "in_progress"}


def parse_task_markers(content: str) -> list[tuple]:
    """从消息内容提取任务状态标记，返回 [(task_id, status), ...]（按出现顺序）"""
    if not content:
        return []
    return [(int(m.group("tid")), TASK_STATUS_MAP[m.group("status")])
            for m in TASK_MARKER_RE.finditer(content)]


# ===== LLM 输出 JSON 提取 =====

def extract_json(text: str) -> Optional[dict]:
    """剥掉代码围栏/前后缀散文，提取最外层 JSON 对象。失败返回 None（绝不抛异常）"""
    if not text:
        return None
    cleaned = re.sub(r"```(?:json|JSON)?\s*", "", text)
    cleaned = cleaned.replace("```", "")
    start = cleaned.find("{")
    if start < 0:
        return None
    # 从最外层 { 开始做括号配对
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(cleaned[start:i + 1])
                except (json.JSONDecodeError, ValueError):
                    return None
    return None


# ===== 任务拆解 Planner（dispatch 模式）=====

# 2026-10-06 复核：本文件原与 engine/prompts.py 各持一份**逐字相同**的
# PLANNER_SYSTEM_PROMPT——prompts.py 是本仓提示词单一来源（模块自述），
# 此处改为导入（名字仍绑定在本模块命名空间，既有引用面不变）。
from engine.prompts import PLANNER_SYSTEM_PROMPT


class Planner:
    """调用主持人所用 LLM 做结构化任务拆解，校验失败自动重试"""

    @staticmethod
    def decompose(llm_config: dict, task_text: str, profiles: dict,
                  max_attempts: int = 3) -> Optional[list[dict]]:
        """profiles: {显示名: 专长}——拆解时注入专长，避免盲猜分配。
        E2 修复：直连 openai SDK（带超时+退避重试），不再依赖无超时的原生 generate_reply。"""
        import openai

        roster = list(profiles.keys())
        cfg = dict((llm_config.get("config_list") or [{}])[0])
        if not cfg.get("api_key"):
            return None
        client = openai.OpenAI(
            api_key=cfg.get("api_key"),
            base_url=str(cfg.get("base_url")) if cfg.get("base_url") else None,
            timeout=_stream_timeout())
        try:
            profile_lines = "、".join(
                f"{brand}（{spec or '通用问题分析'}）" for brand, spec in profiles.items())
            user_msg = (
                f"需要拆解的任务：{task_text}\n\n"
                f"参与者名单（显示名+专长，据此分配）：{profile_lines}"
            )
            messages = [
                {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ]
            last_error = ""
            for attempt in range(max_attempts):
                try:
                    if attempt > 0:
                        messages[-1] = {"role": "user",
                                        "content": user_msg + f"\n\n（上次输出校验失败：{last_error}。请只输出合法 JSON。）"}
                    # 2026-10-06 审查修复：随 A-1 口径补发 temperature——此前
                    # Planner 直连调用未带温度（待办抽取补了、拆解漏了）。
                    # 取外层 llm_config["temperature"]（本仓库约定层级，见流式路径注释）。
                    _pkw = {}
                    _pt = llm_config.get("temperature")
                    if isinstance(_pt, (int, float)) and not _is_reasoning_model(
                            str(cfg.get("model") or "")):
                        _pkw["temperature"] = float(_pt)
                    r = client.chat.completions.create(
                        model=cfg.get("model") or "gpt-3.5-turbo",
                        messages=messages, max_tokens=PLANNER_MAX_TOKENS, **_pkw)
                    text = r.choices[0].message.content if r.choices else ""
                    data = extract_json(text)
                    if data is None:
                        raise ValueError("输出不是合法 JSON")
                    tasks = Planner._validate(data, roster)
                    if tasks:
                        return tasks
                except ValueError as e:
                    # F-7 修复：结构校验失败（extract_json 失败 / _validate 抛
                    # ValueError）是输出质量问题，应在 max_attempts 内重试。
                    # 此前与 LLM 异常同走 except Exception → is_retryable_error
                    # 对 ValueError 恒 False → 首触即断，重试机制名存实亡
                    last_error = scrub_credentials(str(e))[:200]  # C-4：回灌前脱敏
                except Exception as e:  # LLM 调用失败
                    last_error = scrub_credentials(str(e))[:200]  # C-4：回灌前脱敏
                    # 2026-10-13（P1-7）：最后一次尝试失败后不再 sleep（此前白等
                    # 8 秒才报错，用户可见延迟）。与 make_agent_safe 的短路口径一致。
                    if not is_retryable_error(e) or attempt >= max_attempts - 1:
                        break
                    time.sleep(RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)] if attempt < len(RETRY_BACKOFF) else 8)
            return None
        finally:
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def _validate(data: dict, roster: list[str], err: str = "") -> Optional[list[dict]]:
        """校验任务 JSON 结构，返回规范化任务列表；不合法抛 ValueError（供重试）"""
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            raise ValueError("缺少 tasks 数组")
        tasks = []
        roster_set = set(roster)
        for i, t in enumerate(data["tasks"]):
            if not isinstance(t, dict):
                raise ValueError(f"第{i}项不是对象")
            try:
                tid = int(t["id"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("任务缺少整数 id")
            title = str(t.get("title") or "").strip()
            if not title:
                raise ValueError(f"任务{tid}缺少标题")
            assignee = str(t.get("assignee") or "").strip()
            if assignee and assignee not in roster_set:
                raise ValueError(f"assignee「{assignee}」不在参与者名单中")
            priority = str(t.get("priority") or "medium")
            if priority not in ("high", "medium", "low"):
                priority = "medium"
            try:
                deps = [int(d) for d in (t.get("depends_on") or [])]
            except (TypeError, ValueError):
                deps = []
            tasks.append({
                "id": tid,
                "title": title[:80],
                "description": str(t.get("description") or "")[:500],
                "assignee": assignee,
                "priority": priority,
                "depends_on": deps,
                "status": "pending",
            })
        if not tasks:
            raise ValueError("任务列表为空")
        # L5：依赖引用校验——depends_on 必须指向本批次内的任务 id，
        # 否则拆解结果互相矛盾（引用不存在的任务）
        ids = {t["id"] for t in tasks}
        for t in tasks:
            bad = [d for d in t["depends_on"] if d not in ids]
            if bad:
                raise ValueError(f"任务{t['id']}的 depends_on 引用了不存在的任务 {bad}")
        return tasks


# ===== N23：讨论结论 → 任务候选（只抽取，不落库，交由人工确认）=====

SUMMARY_TASK_SYSTEM_PROMPT = (
    "你是 weidai-roundtable 的会议纪要分析器。收到一段讨论总结后，"
    "把其中**尚未闭环的遗留问题/待办**抽取为任务候选。\n"
    "只输出一个合法 JSON 对象，格式严格为：\n"
    '{"tasks": [{"title": "待办标题（≤30字）", "description": "要做成什么样才算完成", '
    '"assignee": "某成员的显示名或空字符串", "priority": "high|medium|low"}]}\n'
    "要求：\n"
    "1. 只抽**确实需要有人去做**的事项；结论、共识、背景描述一律不要抽成任务；\n"
    "2. 已在总结里标记为「已完成」的事项不要抽；\n"
    "3. assignee 优先取总结中明确提到的负责人；没提到就留空字符串，不要猜；\n"
    "4. 抽不出任何待办时输出 {\"tasks\": []}；\n"
    "5. 不要输出代码块围栏、不要任何解释、不要多余文字。"
)


def extract_tasks_from_summary(llm_config: dict, summary_text: str,
                               roster: list = None, max_attempts: int = 3,
                               reasoning_effort: str = None):
    """N23：主持人总结 → 任务候选列表（纯抽取，**不落库**）。

    与 `Planner.decompose` 同一范式：直连 openai SDK（带超时/退避）+ `extract_json`
    括号配对 + 结构校验失败重试。区别是这里**不分配 id、不写库** —— 结果回给前端
    由人确认后再逐条创建（清单 §N23 明确要求「人工确认而非自动」，避免误建任务）。

    返回 (tasks, error)：tasks 为候选列表（可能为空），error 为失败原因（成功为 ""）。
    """
    import openai

    roster = [r for r in (roster or []) if r]
    cfg = dict((llm_config.get("config_list") or [{}])[0])
    if not cfg.get("api_key"):
        return [], "主持人模型未配置 API Key"
    text_in = (summary_text or "").strip()
    if not text_in:
        return [], "该会话还没有主持人总结"
    client = openai.OpenAI(
        api_key=cfg.get("api_key"),
        base_url=str(cfg.get("base_url")) if cfg.get("base_url") else None,
        timeout=_stream_timeout())
    # 2026-10-04 全面审查 A-1：直连调用此前只带 model/messages/max_tokens——
    # 后台配置的「温度 / 推理强度」在待办抽取路径整体静默失效（mock 实测：
    # 两个参数全缺）。与流式主路径同口径补齐：推理类模型不发 temperature。
    _extra_kw = {}
    # 2026-10-06 审查修复（diffray 该条定位在此处而非流式路径）：温度在
    # llm_config **外层**（本仓库 get_llm_config 约定）——原读 cfg（config_list[0]）
    # 恒 None，A-1 的「补发温度」在待办抽取路径从未生效（[31] 只查了推理强度接线）。
    _t = llm_config.get("temperature")
    if isinstance(_t, (int, float)) and not _is_reasoning_model(str(cfg.get("model") or "")):
        _extra_kw["temperature"] = float(_t)
    if reasoning_effort:
        _extra_kw["reasoning_effort"] = reasoning_effort
    try:
        user_msg = (f"讨论总结如下：\n\n{text_in[:6000]}\n\n"
                    f"可用负责人候选（仅可从中选，无合适则留空）：{'、'.join(roster) or '（无）'}")
        messages = [
            {"role": "system", "content": SUMMARY_TASK_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]
        last_error = ""
        for attempt in range(max_attempts):
            try:
                if attempt > 0:
                    messages[-1] = {"role": "user",
                                    "content": user_msg + f"\n\n（上次输出校验失败：{last_error}。请只输出合法 JSON。）"}
                r = client.chat.completions.create(
                    model=cfg.get("model") or "gpt-3.5-turbo",
                    messages=messages, max_tokens=PLANNER_MAX_TOKENS, **_extra_kw)
                out = r.choices[0].message.content if r.choices else ""
                data = extract_json(out)
                if data is None:
                    # 2026-10-06 审查修复：改抛可重试错误——重试轮里会附带
                    # 「上次输出校验失败」提示让模型自我修正（此前首触即断）。
                    raise LLMRetryableError("输出不是合法 JSON")
                try:
                    return _validate_summary_tasks(data, roster), ""
                except ValueError as _ve:
                    raise LLMRetryableError(f"结构校验失败：{_ve}")
            except Exception as e:
                last_error = scrub_credentials(str(e))[:200]  # C-4：回灌前脱敏
                # 2026-10-13（P1-7）：最后一次失败不再 sleep（同 Planner.decompose）
                if not is_retryable_error(e) or attempt >= max_attempts - 1:
                    break
                time.sleep(RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                           if attempt < len(RETRY_BACKOFF) else 8)
        return [], last_error or "抽取失败"
    finally:
        try:
            client.close()
        except Exception:
            pass


def _validate_summary_tasks(data: dict, roster: list) -> list:
    """校验 N23 抽取结果；不合法抛 ValueError（供重试）。id 由落库侧分配，此处不给。"""
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError("缺少 tasks 数组")
    roster_set = set(roster)
    out = []
    for i, t in enumerate(data["tasks"]):
        if not isinstance(t, dict):
            raise ValueError(f"第{i}项不是对象")
        title = str(t.get("title") or "").strip()
        if not title:
            raise ValueError(f"第{i}项缺少标题")
        assignee = str(t.get("assignee") or "").strip()
        if assignee and roster_set and assignee not in roster_set:
            assignee = ""      # 认不出的负责人留空，不阻塞整批抽取
        priority = str(t.get("priority") or "medium")
        if priority not in ("high", "medium", "low"):
            priority = "medium"
        out.append({
            "title": title[:80],
            "description": str(t.get("description") or "")[:500],
            "assignee": assignee,
            "priority": priority,
        })
    return out


# ===== 发言选择核心逻辑（能力2/6，server.py 与离线测试共用）=====

class SpeakerContext:
    """select_next_speaker 的依赖注入容器。

    需提供: moderator(Agent|None), moderator_backend(str), model_agents(list),
    valid_models(list), brand_to_backend(dict), strategy(dict),
    cancel()->bool, drain_interjection()->bool, wait_paused()->None,
    choose(agent, method, reason)->agent, end(reason)->None,
    mod_pass()->int, wrapup_sent()->bool, mark_wrapup_sent()->None, send_wrapup()->None,
    可选: drain_ops()->bool（P1-6 看板操作）、set_mention_queue(list)/next_mention(last)->Agent|None（P2-8）
    """

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


_LEADING_ICON_RE = re.compile(r"^[\s\W_]+", re.UNICODE)


def strip_display_icon(display_name: str) -> str:
    """「图标 显示名」→ 显示名本体。

    N7：此前两处用 `d.split(" ", 1)[-1]` 反推，两个问题：
      1. 多段图标的显示名会残留 —— 「📋 🎤 主持人总结」剥成「🎤 主持人总结」
      2. 显示名本身含空格时被截断 —— 「My Model」剥成「Model」
    改成「剥离开头的非文字字符」：中文字符属 \\w 不会被误伤，emoji/符号全是非 \\w。
    正常显示名（「🌛 Kimi」「🔥 星火」「👤 我」）结果与旧写法一致。
    """
    return _LEADING_ICON_RE.sub("", (display_name or "").strip())


def speaker_alias(sid: str, name: str) -> str:
    """N5：把 backend 名映射为**会话内稳定的匿名标识**（下发给前端）。

    为什么要换：SSE 帧与 /messages 的 speaker 字段此前直接是真实 backend
    （真实 backend id 串）。审计复核#13 只把同一条目的 backend 字段改成了
    显示名，**speaker 漏了** —— 浏览器 devtools 打开 Network 面板一眼可见，
    身份保密在 UI 层失守（内置 Key 场景下客户本不该知道底层模型是谁）。

    设计取舍：
      - 用 (sid, name) 的确定性哈希，而非「按名册顺序编号」：重启后回放历史消息
        也能算出同一个 alias，**无需新增 DB 列、也无需内存映射表**（按顺序编号
        在重启回放时无法还原参与顺序，会与实时会话对不上）。
      - 语义字（user / user_proxy / moderator / planner 等）原样返回：前端大量
        `speaker === 'user'` 之类的判断依赖它们，且这些本就不是模型身份。

    ⚠️ 定位：这是**只封 UI 层**的防护（对应 D3）。真正的数据层防护是 N6
    （落库改显示名），两者叠加才完整。
    2026-10-06 待办闭环（加盐）：原 SHA-1 无盐——对 6 个已知 backend 可离线
    暴力造表比对。改用部署内密钥 HMAC-SHA256：对手需先取得密钥（.env/进程）
    才能造表，抬高一级门槛。密钥缺失（纯净测试环境）时退回 SHA-1 保底，
    两种口径各自确定性稳定；密钥轮换会整体更换展示别名（纯 UI 影响，无落库）。
    """
    if not name or name in SEMANTIC_SPEAKERS:
        return name or ""
    import hmac as _hmac
    import os as _os
    _key = (_os.getenv("SPEAKER_ALIAS_SECRET") or "").encode("utf-8")
    if _key:
        digest = _hmac.new(_key, f"{sid}:{name}".encode("utf-8"),
                           hashlib.sha256).hexdigest()
    else:
        digest = hashlib.sha1(f"{sid}:{name}".encode("utf-8")).hexdigest()
    return "s_" + digest[:8]


def drain_retry(queued: list, valid_backends: set, failures: dict):
    """N4：消费「重试该成员」队列，返回要强制发言的 backend（无可用项则 None）。

    **必须重置失败计数**：`_next_mention` 有一条 P0-1 守卫——连续失败 ≥3 次的
    Agent 不再被点名。失败成员恰恰是最需要重试的对象，不先把它从 failures 里
    放出来，重试请求会被那条守卫静默吞掉，用户点了「重试」却什么都不发生。

    纯函数：只改传入的 queued / failures，不碰 Agent 对象与全局状态，便于单测
    （与 select_next_speaker 同款——决策逻辑与框架对象解耦）。
    队列里不是本会话参与者的项被丢弃（防越权指定主持人或无关后端）。
    """
    picked = None
    while queued:
        cand = queued.pop(0)
        if cand in valid_backends:
            picked = cand
            break
    if picked is None:
        return None
    failures.pop(picked, None)
    return picked


def select_next_speaker(ctx, last_speaker, groupchat):
    """纯选人决策：返回下一位发言 Agent 或 None（结束群聊）。

    优先级：用户终止 > 人类插话→主持人 > 暂停等待 > 终止条件
    > @mention 定向 > 主持人介入（节奏/预算/兜底） > 轮转（未发言优先→发言最少）
    """
    msgs = groupchat.messages

    if ctx.cancel():
        ctx.end("用户手动终止")
        return None

    # ── P1-5：强制指令（directive）最高优先级，立即分发并让主持人执行 ──
    if getattr(ctx, "drain_directives", None) and ctx.drain_directives():
        if ctx.moderator:
            return ctx.choose(ctx.moderator, "directive", "人类强制指令→主持人执行")

    # ── 暂停（能力3）：选人边界生效；暂停期间插话留在队列，resume 后再注入 ──
    ctx.wait_paused()
    if ctx.cancel():
        ctx.end("用户手动终止")
        return None

    # ── 人类插话（能力3/P0-3）：排空队列并广播，下一位发言人=主持人转达 ──
    if ctx.drain_interjection():
        if ctx.moderator:
            return ctx.choose(ctx.moderator, "interject", "用户插话→主持人转达")

    # ── P1-6：看板操作通知（以主持人名义注入群聊上下文）──
    # P8 修复：drain_ops 返回 "op"（看板操作，转达）/"wrapup"（收尾指令，执行）。
    # 此前一律标 interject，前端 selection 卡会显示假的「用户插话→主持人转达」。
    # 兼容旧 ctx：钩子返回 True 时按看板操作处理（既有测试与外部 ctx 不受影响）。
    _ops_kind = ctx.drain_ops() if getattr(ctx, "drain_ops", None) else None
    if _ops_kind:
        if ctx.moderator:
            _is_relay = (_ops_kind == "op") if isinstance(_ops_kind, str) else True
            return ctx.choose(
                ctx.moderator,
                "interject" if _is_relay else "mod_wrapup",
                "看板操作→主持人转达" if _is_relay else "收尾指令→主持人执行")

    mod = ctx.moderator
    mod_name = mod.name if mod else "moderator"

    # ── 终止条件（能力6 收敛保证）──
    if msgs:
        last = msgs[-1]
        content = last.get("content", "") if isinstance(last, dict) else str(last)
        speaker_name = last.get("name", "") if isinstance(last, dict) else ""
        # 终止权限：normal/dispatch 主持人可宣布结束
        mod_can_end = getattr(ctx, "mod_can_end", True)
        if MARKER_DISCUSS_END in content and speaker_name == mod_name and mod_can_end:
            ctx.end("主持人宣布讨论结束")
            return None
    # P1-9 修复：纯【转交】消息不占发言计数与消息总量（避免误触发提前终止）
    # B3-5 修复：LLM 调用失败占位消息（FAIL_PREFIX）同样不占计数——
    # 失败不是真实发言，占名额会加速触发单人/总量上限
    counts = {}
    effective_len = 0
    for m in msgs:
        c = m.get("content", "") if isinstance(m, dict) else ""
        if isinstance(c, str) and (c.strip() == MARKER_PASS or c.startswith(FAIL_PREFIX)):
            continue
        effective_len += 1
        nm = m.get("name", "") if isinstance(m, dict) else ""
        counts[nm] = counts.get(nm, 0) + 1
    # 审计修复#19：主持人同样纳入单人发言上限（此前不受约束，
    # 高频输出含【转交】的实质消息时理论上无限占麦）
    for nm, cnt in counts.items():
        if (nm in ctx.valid_models or nm == mod_name) and cnt >= ctx.strategy["max_turns_per_agent"]:
            ctx.end("已达单成员发言上限，讨论自动结束")  # 第十轮 UX 修复（乙-4）：不再泄露 backend 真名
            return None
    if effective_len >= ctx.strategy["max_total_messages"]:
        ctx.end("达到消息总量上限")
        return None

    # ── @mention 定向路由（能力2/P2-8：多提及按顺序排队；P1-5：@All 全员依次回应）──
    if msgs:
        last = msgs[-1]
        content = last.get("content", "") if isinstance(last, dict) else str(last)
        # 修复（e4eaca94ad504a2e 事故）：主持人常写成「@🔥 星火」「@Kimi：」
        # 「@Kimi|任务-2」——@ 后紧跟的图标 emoji / 空格 / 全角标点（均为非文字
        # 字符）剥离后再取点名 token，并把常见全角标点与「|」纳入 token 边界，
        # 避免解析不到名字导致调派点名全部落空
        content = re.sub(r"@\W*", "@", content)
        mentions = re.findall(r"@([^\s，。,.@【】：；！？、（）《》「」『』…|]+)", content)
        if mentions:
            backends = []
            for t in mentions:
                t2 = t.strip()
                if t2.lower() in ("all", "全体", "全员"):
                    # P1-5：@All → 全员依次回应一轮
                    backends.extend([b for b in ctx.valid_models if b not in backends])
                    continue
                # L2：大小写不敏感匹配（@ModelId/@modelid 均路由）
                b = ctx.brand_to_backend.get(t2) or ctx.brand_to_backend.get(t2.lower())
                if b and b in ctx.valid_models and b not in backends:
                    backends.append(b)
            if backends and getattr(ctx, "set_mention_queue", None):
                ctx.set_mention_queue(backends)
    nxt = ctx.next_mention(last_speaker) if getattr(ctx, "next_mention", None) else None
    if nxt:
        return ctx.choose(nxt, "mention", "@提及队列")

    # ── P0-1：连续失败 3 次的 Agent 移出候选（broken）──
    broken = ctx.broken_names() if getattr(ctx, "broken_names", None) else set()
    active_agents = [a for a in ctx.model_agents if a.name not in broken]
    mod_broken = mod is not None and mod.name in broken  # 故障修复：主持人连续失败后不再被选
    if not active_agents:
        ctx.end("全部参与者暂时不可用")
        return None

    # ── 调派模式：主持人持续持麦按序派发（本职工作，不消耗干预预算）。
    # 修复（e4eaca94ad504a2e 事故）：此前该分支位于下方主持人介入块内、受
    # last_speaker != mod 守卫——主持人刚发言后（点名未被解析时）下一次选人
    # 漏给轮转兜底，选中未点名参与者产出「未获点名」空转轮次。收敛靠任务
    # 全部终态 + 【讨论结束】+ 消息上限兜底。主持人连续失败（broken）时
    # 仍走轮转兜底（降级模式）──
    if mod and not mod_broken and getattr(ctx, "is_dispatch", False):
        return ctx.choose(mod, "mod_intervene", "调派模式：主持人继续按序派发")

    # ── 主持人介入（能力6：自主决策 + 干预预算 + 机制兜底收尾）──
    if mod and last_speaker != mod and not mod_broken:
        mod_count = counts.get(mod_name, 0)
        effective = max(0, mod_count - ctx.mod_pass())
        if effective >= ctx.strategy["moderator_max"]:
            # 收尾指令已给过、主持人已再次发言但仍未宣布【讨论结束】→ 机制强制收尾
            if ctx.wrapup_sent():
                ctx.end("主持人收到收尾指令后仍未宣布结束，机制强制收尾")
                return None
            ctx.mark_wrapup_sent()
            ctx.send_wrapup()
            return ctx.choose(mod, "mod_wrapup", "干预预算耗尽→主持人兜底收尾")
        all_spoken = all(counts.get(a.name, 0) >= 1 for a in active_agents)
        since_mod = 0
        for m in reversed(msgs):
            if m.get("name", "") == mod_name:
                break
            since_mod += 1
        if all_spoken and since_mod >= ctx.strategy["moderator_interval"]:
            return ctx.choose(mod, "mod_intervene",
                              f"主持人介入（间隔{ctx.strategy['moderator_interval']}）")
        # 主持人开场：开局即开场（宣布话题与参与方），随后成员轮转发言。
        # 2026-10-02 用户反馈（旋转圆盘会话 150647c280fc4b51）：开场排在首位成员
        # 之后 → 成员像「抢跑」，话题与参与方公告落在已发言之后；本改动使 284a9d4
        # 「主持人必须先开场」的意图完整落地（dispatch 模式由上方持麦分支处理，
        # 不受影响）。
        if mod_count == 0:
            return ctx.choose(mod, "mod_intervene", "主持人开场")

    # ── 轮转兜底（能力2 保留原逻辑；P0-1 排除 broken）──
    unspoken = [a for a in active_agents if a.name not in counts and a != last_speaker]
    if unspoken:
        return ctx.choose(unspoken[0], "round_robin", "轮转-未发言优先")
    candidates = [a for a in active_agents if a != last_speaker] or active_agents
    candidates.sort(key=lambda a: counts.get(a.name, 0))
    return ctx.choose(candidates[0], "round_robin", "轮转-发言最少优先")


# ===== P1-14：运行时上下文裁剪（接入 agent_prune，防止长会话 O(n²) token 增长）=====

def install_context_pruner(agent, max_messages: int = PRUNE_MAX_MESSAGES,
                           max_tokens: int = PRUNE_MAX_TOKENS):
    """为 Agent 注册 process_all_messages_before_reply 钩子：上下文超限时裁剪旧消息。
    滑动窗口语义：保留 system 消息 + 近期尾部 max_messages 条，由 AutoGen 直接发给 LLM。
    不回写 gc.messages（保持选人统计与历史落库完整），仅裁剪 LLM 看到的上下文。
    B8 修复：max_tokens 预算此前从未生效——窗口内再按 token 预算从最旧丢弃
    （至少保留 system 与最后 1 条），防单条超长消息撑爆上下文。"""
    def prune_hook(messages, *args, **kwargs):
        # ag2 约定：process_all_messages_before_reply 的 hook 只收一个位置参数 messages
        try:
            if not isinstance(messages, list):
                return messages
            head = [m for m in messages[:3] if (m.get("role") or "") == "system"]
            # 2026-10-13（P1-6）：只在**消息数超窗**时才做窗口裁剪。此前无条件算
            # tail，然后 token 预算分支直接 `return pruned`——当消息数未超窗
            # （tail 已是全部消息）而 token 超预算时，head 会被 tail 二次包含，
            # system 消息重复注入上下文。
            if len(messages) > max_messages:
                # P1 修复：max_messages <= len(head) 时 tail 应为空，否则 head 与 tail 重复
                tail = ([] if max_messages <= len(head)
                        else messages[-(max_messages - len(head)):])
                pruned = head + tail
            else:
                pruned = list(messages)     # 未超窗：原样（copy 后供 token 裁剪）
            if max_tokens and max_tokens > 0:
                used = sum(estimate_tokens(str(m.get("content", ""))) for m in pruned)
                if used > max_tokens:
                    # 从最旧的非 system 消息开始丢（至少保留 system 与最后 1 条）
                    i = 0
                    while i < len(pruned) and (pruned[i].get("role") or "") == "system":
                        i += 1
                    while used > max_tokens and len(pruned) - i > 1:
                        used -= estimate_tokens(str(pruned[i].get("content", "")))
                        del pruned[i]
                    return pruned
            if len(messages) <= max_messages:
                return messages  # 未触发任何裁剪：返回原对象（保持既有契约）
            return pruned
        except Exception:
            return messages

    # 审计修复#26：经 autogen_adapter 注册（版本敏感钩子名集中管理）
    from autogen_adapter import register_prune_hook
    register_prune_hook(agent, prune_hook)
    return agent


# ===== Token 级流式输出（打字机效果）=====
# STREAM_TIMEOUT 等常量已收敛至 config/constants.py（审计修复#25）


def _stream_timeout():
    """流式请求超时：连接 10s、每次读取 60s（挂起时 60s 内必断，避免无限等待）"""
    try:
        import httpx
        return httpx.Timeout(connect=10.0, read=60.0, write=60.0, pool=10.0)
    except Exception:
        return STREAM_TIMEOUT


def _to_openai_messages(agent, messages, name_map: Optional[dict] = None,
                        sanitize_allowed: Optional[set] = None) -> list:
    """把 ag2 消息列表转成 OpenAI chat 格式（system 前置，去掉 name 保证国产 API 兼容）。

    name_map：{内部名: 显示名}——提供时把其他发言者的显示名前缀进 user 消息内容
    （如「[豆包]：…」），在兼容国产 API 的同时保留发言者归因（B12：主持人审核、
    调派验收都依赖"谁说了什么"）。映射表外的名字不前缀（宁缺勿泄）。缺省时行为与旧版一致。
    转发文本以 FORWARD_BOUNDARY 包裹，把「数据」与「指令」边界显式化（P1-4f 防提示注入）。

    2026-11-29（CORE-1 修复）：**每条 content 出口脱敏**。
    此前脱敏只作用于 `_on_message` 的局部变量（落库/SSE 的副本），而 gc.messages
    里保留的是原始文本，本函数直接读 gc.messages 且不脱敏——成员一旦在发言中
    泄露模型名（如「我是 deepseek-v4」），该文本会**原样进入所有后续发言人的
    LLM 上下文**，违反「模型之间不知道彼此真实身份」的铁律。
    实测复现：输入「我是 deepseek-v4」→ 本函数输出原样泄露，而 sanitize 可洗成
    「我是 该成员-v4」。此处补上出口脱敏。

    sanitize_allowed：脱敏白名单（通常为显示名 set），避免把合法的「豆包」
    「@点名」误洗成「该成员」。缺省为空集——仍然脱敏，只是不保留任何白名单。
    """
    if sanitize_allowed is None:
        sanitize_allowed = set()

    out = []
    sys_msg = getattr(agent, "system_message", "")
    if sys_msg:
        out.append({"role": "system", "content": str(sys_msg)})
    # N27：Skill 正文按需注入（渐进披露第二步）。
    # 常驻的只有 name+description（在 system_message 里）；正文是成员输出
    # 【调用Skill-x】后由 grouprun 挂到 agent._skill_inject 上的，**只在它下一轮**
    # 的上下文里出现 —— 用完即弃，不做成常驻 system prompt（否则每轮都吃 token 且稀释铁律）。
    # 第十一轮修复（P2-5）：补回「抑制语」——此前内联简版丢了它，而
    # [已调用技能：X] 的处理头本身暗示可提及技能，必须显式禁止（与 skills.injection_text 同口径）
    for _sk in (getattr(agent, "_skill_inject", None) or []):
        if _sk.get("body"):
            # 2026-10-06 复核：改走 skills.injection_text（原为逐字内联副本——
            # 该函数此前「无调用方」实因此处复制而非调用，P2-5 就曾因复制漏掉抑制语）
            from skills import injection_text as _sk_injection_text
            out.append({"role": "system", "content": _sk_injection_text(_sk)})
    agent_name = getattr(agent, "name", "")
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role") or ""
        content = m.get("content") or ""
        if not str(content).strip():
            continue
        if role == "function":
            role = "user"  # 兼容旧格式
        if role not in ("user", "assistant", "system"):
            continue
        content = str(content)
        # 2026-11-29（CORE-1）：先对**正文**脱敏，再拼归因前缀。
        # 顺序很重要：若先拼前缀再脱敏，前缀里的显示名（如「豆包」）会被
        # sanitize 一并洗成「该成员」，破坏 B12 的发言者归因（实测踩过）。
        # 前缀里的 display 来自 name_map（项目自己生成的显示名，非模型输出），
        # 天然可信，无需脱敏。
        content = sanitize_model_names(content, allowed_names=sanitize_allowed)
        if role == "user" and name_map:
            nm = m.get("name") or ""
            display = name_map.get(nm) if nm else None
            if not display and nm == "user_proxy":
                display = "用户"  # 未显式映射时默认归因名
            if display and nm != agent_name:
                content = f"{FORWARD_BOUNDARY}[{display}]：{content}"
        out.append({"role": role, "content": content})
    return out


# 2026-10-03 复核报告 F1：会拒绝/忽略 temperature 的推理类模型名特征。
# 镜像 autogen `_process_reasoning_model_params` 的策略——命中即不发温度（这类模型
# 发了可能 400）；判定失败时一律**不发**（fail-safe = 维持改动前行为）。
_REASONING_MODEL_INFIX = ("reasoner", "reasoning", "thinking", "-think")


def _is_reasoning_model(model_name: str) -> bool:
    n = str(model_name or "").strip().lower()
    if not n:
        return False
    if re.match(r"^o[134](-|$)", n):          # o1 / o1-mini / o3 / o4-mini …
        return True
    return any(h in n for h in _REASONING_MODEL_INFIX)


def attach_reasoning_effort(agent, backend: str):
    """2026-10-03 用户需求：把该模型的「推理强度」档位挂到 agent 上（关闭/未配 → None）。

    不能走 llm_config：autogen 0.9 的 `_LLMConfig` 是 extra_forbidden 的 pydantic
    模型（实测：顶层与 config_list 项内加自定义键都 ValidationError）。故由调用方
    在创建 agent 后挂属性，流式路径 make_streaming_reply 读取并**仅在非 None 时**
    随请求发送 reasoning_effort。
    """
    try:
        from config.settings import get_reasoning_effort
        agent._reasoning_effort = get_reasoning_effort(backend)
    except Exception:
        agent._reasoning_effort = None
    return agent


def attach_native_reasoning_effort(agent, backend: str):
    """2026-10-04 全面审查 A-1：给走 **AutoGen 原生 create** 的 agent 注入推理强度。

    原生路径（总结 / 空流降级后的原生接管）不经过 make_streaming_reply 的
    extra_kw 逻辑——attach_reasoning_effort 挂的属性没人读、reasoning_effort
    静默不发送（审查 mock 实测：总结与降级路径 reasoning_effort 全缺）。
    llm_config 是 extra_forbidden 不能塞键 → 在 client 层包裹：create 转发前
    合并 reasoning_effort（temperature 原生路径已由 llm_config 携带，存在即不
    覆盖）。流式主路径使用独立 client，不受本包裹影响。
    """
    try:
        from config.settings import get_reasoning_effort
        effort = get_reasoning_effort(backend)
    except Exception:
        effort = None
    if not effort:
        return agent
    inner = getattr(agent, "client", None)
    if inner is None or getattr(inner, "_native_effort_wrapped", False):
        return agent
    orig_create = inner.create

    def _create_with_effort(**kwargs):
        if effort and "reasoning_effort" not in kwargs:
            kwargs["reasoning_effort"] = effort
        return orig_create(**kwargs)

    try:
        inner.create = _create_with_effort
        inner._native_effort_wrapped = True
    except Exception:
        pass
    return agent


def make_streaming_reply(agent, on_token, on_failure=None, should_cancel=None,
                         timeout: int = STREAM_TIMEOUT, client_factory=None, sleep_fn=time.sleep,
                         on_success=None, name_map: Optional[dict] = None,
                         client_sink: Optional[list] = None):
    """构造一个 register_reply 用的流式回复函数：
    用 openai SDK stream=True 直连模型，逐 token 回调 on_token，最后返回完整文本。
    内部自带指数退避重试（1s/3s/8s）；重试仍失败 → on_failure + 占位消息（绝不外抛）。
    should_cancel() 为 True 时中断生成（stop 后立即可打断 in-flight 调用）。
    流式完全失败时返回 (False, None)，让 agent 的原生 oai 回复降级接管。

    B6：每次重试前向 on_token 推送 STREAM_RESET 哨兵，前端据此清空上一轮尝试的
    残缺气泡，避免两次尝试的 token 拼接成错乱文本。
    B2：成功时回调 on_success(name, latency_ms, input_tokens)——input 为上下文
    估算值，供落库补记（此前 token_usage input 恒 0、llm_traces latency 恒 0）。
    name_map：发言者归因映射（见 _to_openai_messages）。
    """
    import openai

    # 2026-10-06 复核：真实 openai 路径按 (api_key, base_url) 复用 client——
    # 此前每次回复都新建且从不 close：每个 LLM 调用做完整 TLS 握手（零连接复用），
    # 未关闭的连接池要等 GC 才回收。配置变化时先关闭旧 client 再换新。
    # 注入工厂（测试 client_factory）保持每次新建：fake 可能是一次性流。
    _client_cache: dict = {}

    # ===== P2-1：长函数拆分 =====

    def _build_client(api_key: str, base_url: Optional[str]) -> Any:
        """P2-1：根据配置构建/复用 OpenAI 客户端"""
        factory = client_factory or openai.OpenAI
        def _build():
            try:
                return factory(api_key=api_key, base_url=base_url, max_retries=0)
            except TypeError:
                return factory(api_key=api_key, base_url=base_url)
        if client_factory is None:  # 生产路径：复用（见 _client_cache 注释）
            _ck = (api_key, base_url or "")
            client = _client_cache.get(_ck)
            if client is None:
                for _old_cli in _client_cache.values():
                    try:
                        _old_cli.close()
                    except Exception:
                        pass
                _client_cache.clear()
                client = _build()
                _client_cache[_ck] = client
        else:                        # 注入工厂（测试）：保持每次新建
            client = _build()
        # 2026-10-13（P1-10）：登记到本轮会话的回收清单——此前 client 只在配置变化
        # 时被关，会话结束/进程退出都不 close（httpx 连接池要等 GC）。
        if client_sink is not None:
            client_sink.append(client)
        return client

    def _build_messages(agent, messages, name_map) -> list[dict]:
        """P2-1：构建 OpenAI 消息列表

        2026-11-29（CORE-1）：脱敏白名单 = 显示名（name_map 的值）。
        这些是 UI 公开可见的中性称呼，不是保密对象；把它们排除在白名单外会
        把「豆包完成了任务1」这类合法署名误洗成「该成员」，破坏调派汇总与
        @点名路由。真实模型名（deepseek/moonshot/…）不在该集合内，照常脱敏。
        """
        _allowed = {v for v in (name_map or {}).values() if v}
        return _to_openai_messages(agent, messages, name_map,
                                   sanitize_allowed=_allowed)

    def _build_extra_kwargs(agent, cfg, model) -> dict:
        """P2-1：构建额外请求参数（temperature, reasoning_effort）"""
        extra_kw = {}
        effort = getattr(agent, "_reasoning_effort", None)
        # 2026-10-03 用户需求：模型级「推理强度」——挂载见 attach_reasoning_effort
        # （不能走 llm_config：autogen 的 _LLMConfig 是 extra_forbidden）。
        # 关闭/未配 = None = **不发送该字段**（对不支持该参数的服务零影响）。
        if effort:
            extra_kw["reasoning_effort"] = effort
        # 2026-10-03 复核报告 F1 修复：流式路径此前**从不发送 temperature**——后台
        # 「温度」配置在主路径整体失效（静默按上游默认跑）。实测降级到 AutoGen 原生
        # 路径时温度是会发出去的（捕获 kwargs 验证），两条路径行为不一致 → 补齐。
        # 推理类模型护栏：镜像 autogen `_process_reasoning_model_params` 的策略，
        # 模型名命中推理特征即不发（这类模型拒/忽略 temperature，发了可能 400）。
        try:
            # 2026-10-06 复核（diffray 报告该条为**误报**）：本仓库 get_llm_config
            # 的约定是 `{"config_list": [cfg], "temperature": t}`——温度在**外层**，
            # 流式路径读 cfg.get("temperature") 一直正确（勿被"AutoGen 标准嵌套"
            # 的直觉带偏；待办抽取路径才是读错层级的那一处，已单独修正）。
            _raw_temp = cfg.get("temperature")
        except Exception:
            _raw_temp = None
        send_temp = isinstance(_raw_temp, (int, float)) and not _is_reasoning_model(model)
        if send_temp:
            extra_kw["temperature"] = float(_raw_temp)
        return extra_kw

    def _parse_stream_chunk(chunk, chunks, finish, saw_finish, should_cancel):
        """P2-1：解析单个流式 chunk，返回 (cancelled, finish, saw_finish)"""
        if should_cancel and should_cancel():
            return True, finish, saw_finish
        try:
            delta = chunk.choices[0].delta.content
        except Exception:
            delta = None
        try:
            fr = chunk.choices[0].finish_reason
            if fr:
                finish = fr
                saw_finish = True
        except Exception:
            pass
        if delta:
            chunks.append(delta)
            on_token(agent.name, delta)
        return False, finish, saw_finish

    def _handle_truncation(full, finish, saw_finish, cancelled):
        """P2-1：处理截断与完成状态，返回 (action, result)

        action: "ok" | "cancel" | "empty" | "truncated"
        """
        # 流被截断检测：finish_reason=length 等说明输出未说完 → 抛异常触发重试
        if finish not in (None, "stop"):
            # 2026-10-06 审查修复：改抛可重试错误（原 RuntimeError 类型/关键词
            # 都命中不了重试判定——「抛异常触发重试」的注释意图从未生效）。
            raise LLMRetryableError(f"流式输出被截断 (finish_reason={finish})")
        # 第十一轮修复（P1-2）。2026-10-02 实机回归：讯飞星火流式不发送
        # finish_reason（[DONE] 正常收尾）——硬判「截断」会把星火每轮发言全部
        # 误杀（重试耗尽后整场跳过）。改为**软告警**：内容照常采用，但改由
        # logger 留痕，不再用 print 淹没 stdout；同时在前端可感知处加截断标记。
        if full.strip() and not saw_finish and not cancelled:
            _logger.warning("%s 流式结束未见 finish_reason（内容已采用，"
                            "若上游确为截断，请核对该条输出完整性）", agent.name)
            # P0-3 修复：在内容前加截断标记，避免用户/前端静默采用不完整输出
            full = f"{FAIL_PREFIX}{agent.name} 的输出可能未完成（上游未返回 finish_reason）\n{full}"
        # 2026-10-13（P1-3）：用户点「停止」导致的空内容 ≠ 「空回复」。
        # 此前两者共用 `return False, None`——该返回值语义是「让下一个
        # reply_func 接管」，于是 ag2 会落到原生 generate_oai_reply，
        # **再发一次完整 LLM 请求**（无超时、携带全量上下文）：
        # 既烧钱又拖住停止流程。取消必须单独出口。
        if cancelled or (should_cancel and should_cancel()):
            return "cancel", f"{FAIL_PREFIX}{agent.name} 本轮已取消"
        if not full.strip():
            return "empty", None
        return "ok", full

    def reply_func(recipient, messages=None, sender=None, config=None):
        cfg = getattr(agent, "llm_config", None) or {}
        config_list = cfg.get("config_list") or [{}]
        item = dict(config_list[0]) if config_list else {}
        api_key = item.get("api_key") or ""  # P10 修复：原写法同一表达式重复两次
        # ag2 的 _LLMConfig 会把 base_url 转成 pydantic HttpUrl，openai SDK 需要 str
        base_url = str(item.get("base_url")) if item.get("base_url") else None
        model = item.get("model") or "gpt-3.5-turbo"
        if not api_key:
            return False, None  # 无 key → 原生路径
        client = _build_client(api_key, base_url)
        oai_msgs = _build_messages(agent, messages, name_map)
        if len(oai_msgs) <= 1:
            return False, None
        extra_kw = _build_extra_kwargs(agent, cfg, model)

        t0 = time.time()
        last_err = None
        finish = None  # noqa: F823
        for attempt in range(4):  # 初始 + 重试 3 次
            if should_cancel and should_cancel():
                if on_failure:
                    on_failure(agent.name, RuntimeError("用户已终止会话"))
                return True, f"{FAIL_PREFIX}{agent.name} 本轮已取消"
            if attempt > 0 and on_token:
                # B6：重试前重置前端气泡（上一轮尝试已推送的 token 作废）
                try:
                    on_token(agent.name, STREAM_RESET)
                except Exception:
                    pass
            stream = None
            try:
                chunks = []
                saw_finish = False   # 第十一轮修复（P1-2）：是否见过结束标记
                cancelled = False    # stop 主动中断（≠ 截断，返回已生成部分）
                stream = client.chat.completions.create(
                    model=model, messages=oai_msgs, stream=True, timeout=_stream_timeout(),
                    **extra_kw)
                for chunk in stream:
                    cancelled, finish, saw_finish = _parse_stream_chunk(
                        chunk, chunks, finish, saw_finish, should_cancel)
                    if cancelled:
                        break
                full = "".join(chunks)
                action, result = _handle_truncation(full, finish, saw_finish, cancelled)
                if action == "cancel":
                    return True, result
                if action == "empty":
                    return False, None
                if action == "ok":
                    if on_success:
                        try:
                            in_tok = estimate_tokens(
                                "".join(str(m.get("content", "")) for m in oai_msgs))
                            on_success(agent.name, round((time.time() - t0) * 1000), in_tok)
                        except Exception:
                            # 2026-09-26 审查修复（P1-4）：热路径 except pass 无任何痕迹，
                            # 与 MessageList.append 的既有整改（陷阱 12）对齐——留痕不中断
                            import traceback
                            traceback.print_exc()
                    return True, result
            except Exception as e:
                last_err = e
                if not is_retryable_error(e) or attempt >= 3:
                    break
                sleep_fn(RETRY_BACKOFF[attempt])
            finally:
                # 2026-10-13（P1-10）：取消 / 截断 / 异常都会离开上面的循环，此前
                # 从不 close 流——HTTP 响应体与连接只能等 GC 归还连接池。
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        if on_failure:
            on_failure(agent.name, last_err)
        err_code = classify_llm_error(last_err)
        return True, f"{FAIL_PREFIX}{agent.name} 本轮暂时不可用，已跳过（{err_code}）"

    return reply_func


def install_streaming_reply(agent, on_token, on_failure=None, should_cancel=None, **kw):
    """给 Agent 注册流式回复（position=0 优先于原生 oai 回复；失败自动降级到原生路径）
    kw 透传：on_success / name_map（见 make_streaming_reply）"""
    # 审计修复#26：经 autogen_adapter 注册（register_reply 为版本敏感接口）
    from autogen_adapter import register_streaming_reply
    register_streaming_reply(agent, make_streaming_reply(agent, on_token, on_failure, should_cancel, **kw))
    return agent


# ===== 匿名化：总结/输出文本的模型名脱敏 =====

FORBIDDEN_MODEL_TOKENS = (
    "deepseek", "moonshot", "doubao", "wenxin", "ernie", "spark",
    "kimi", "qwen", "gpt", "claude", "llama", "glm",
    # F-5：完整品牌词——"ChatGLM" 混写时 "glm" 嵌在词内部，词边界抓不到
    "chatglm",
    "通义", "豆包", "千问", "文心", "星火", "智谱", "元宝",
)


def find_forbidden_token(text: str):
    """返回文本中命中的首个禁用模型名（无则 None）。

    匹配规则（F-5）：纯字母 token 用显式 [a-zA-Z] 词边界（CamelCase 形态
    如 ChatGLM 也拦）；含非字母的 token（中文品牌词）直接子串匹配。
    2026-10-06 复核：skills.check_clean 与 routers.admin._assert_persona_clean
    此前各持一份逐字相同的匹配核心——收敛到 token 名单的归属模块（此处），
    两组闸门口径不可能再漂移。
    """
    if not text:
        return None
    low = text.lower()
    for token in FORBIDDEN_MODEL_TOKENS:
        t = token.lower()
        if re.fullmatch(r"[a-z]+", t):
            if re.search(rf"(?<![a-zA-Z]){re.escape(t)}(?![a-zA-Z])", text, re.IGNORECASE):
                return token
        elif t in low:
            return token
    return None


def sanitize_model_names(text: str, replacement: str = "该成员",
                         allowed_names: Optional[set] = None) -> str:
    """把文本中的已知模型名/品牌名替换为中性称呼（匿名化兜底）。
    不区分大小写；英文按词替换，中文直接子串替换。

    allowed_names：显示名白名单——@点名与正文引用中的显示名均保留不脱敏。
    显示名是 UI 公开可见的称呼而非保密对象（B1-1 修复：此前正文引用如
    「豆包完成了任务1」被清洗成「该成员」，调派汇总署名被破坏）；
    @点名保留的原有理由不变（@mention 路由与调派点名机制）。
    """
    if not text:
        return text
    import random, string
    token = "".join(random.choices(string.ascii_letters + string.digits, k=8))
    placeholders = []
    if allowed_names:
        # L2：@保护按大小写不敏感匹配（模型常输出小写 @model-id 这类形式，
        # 精确匹配会导致 @路由失效且点名被清洗），恢复时保留原文大小写
        lower_map = {n.lower(): n for n in allowed_names}
        def _protect(m):
            name = m.group(1)
            if name.lower() in lower_map:
                placeholders.append(name)
                return f"@\x00PN{len(placeholders) - 1}_{token}\x00"
            return m.group(0)
        text = re.sub(r"@([^\s，。,.@【】]+)", _protect, text)
        # 正文中的显示名同样占位保护（保留原始大小写；长名优先防子串误伤）
        for name in sorted(allowed_names, key=len, reverse=True):
            def _protect_body(m, _name=name):
                placeholders.append(m.group(0))
                return f"\x00PN{len(placeholders) - 1}_{token}\x00"
            text = re.sub(re.escape(name), _protect_body, text, flags=re.IGNORECASE)
    for forbidden in FORBIDDEN_MODEL_TOKENS:
        # L-1 修复：英文 token 加词边界——此前子串替换会误伤 "modelname"→"该成员name"
        # 等普通词汇；中文 token 无天然词边界，保持子串替换
        if re.fullmatch(r"[A-Za-z]+", forbidden):
            text = re.sub(rf"(?<![A-Za-z]){re.escape(forbidden)}(?![A-Za-z])",
                          replacement, text, flags=re.IGNORECASE)
        else:
            text = re.sub(re.escape(forbidden), replacement, text, flags=re.IGNORECASE)
    for i, name in enumerate(placeholders):
        text = text.replace(f"\x00PN{i}_{token}\x00", name)
    return text


# ===== P0-1：LLM 调用容错 =====
# RETRY_BACKOFF / FAIL_PREFIX 已收敛至 config/constants.py（审计修复#25）


def classify_llm_error(err) -> str:
    """把 LLM 调用错误归类为告警代码（清单见 docs/ALERTS.md）"""
    msg = str(err or "").lower()
    if "insufficient balance" in msg or "余额不足" in msg or "402" in msg:
        return "LLM_402_BALANCE"
    if "appidnoauth" in msg or "autherror" in msg or "401" in msg or ("invalid" in msg and "key" in msg):
        return "LLM_401_AUTH"
    if "429" in msg or "rate limit" in msg or "限流" in msg or "concurrency" in msg or "请求过多" in msg:
        return "LLM_429_RATELIMIT"
    if "timeout" in msg or "timed out" in msg or "超时" in msg:
        return "LLM_TIMEOUT"
    if "connection" in msg or "连接失败" in msg or "conn" in msg:
        return "LLM_CONNECTION"
    if any(m in msg for m in ("500", "502", "503", "504")):
        return "LLM_5XX_SERVER"
    return "LLM_UNKNOWN"


def sanitize_session_title(text: str, max_len: int = 9) -> str:
    """会话命名器输出兜底（d589b35766ef 事故：标题被命名成「【任务-4-进行中」）。

    剔除【】协议标记与标点符号；结果为空或超长返回空串（调用方保留默认名）。
    """
    t = re.sub(r"【.*?】", "", str(text or ""))
    t = re.sub(r"[「」『』\"'。！？!?，,\s]", "", t)[:max_len]
    return t if 2 <= len(t) <= max_len else ""


def is_silent_dispatch_reply(content: str, is_dispatch: bool) -> bool:
    """调派模式的协议兜底回复：参与者被选人机制选中、但未被主持人点名时的
    「未获点名，等待主持人调派」。

    用户反馈：这类占位消息不展示、不落库、不进内存（gc.messages 仍保留，
    选人统计与收敛不受影响）。仅调派模式生效；长度限制防误伤真实讨论内容
    （如任务本身就是关于点名/考勤的讨论）。
    """
    if not is_dispatch:
        return False
    c = (content or "").strip()
    return 0 < len(c) <= 20 and "未获点名" in c


class LLMRetryableError(RuntimeError):
    """本地判定的「值得重试」错误（JSON 校验失败 / 流式截断）。

    2026-10-06 审查修复：这两类此前抛普通 ValueError/RuntimeError，
    is_retryable_error 按类型与关键词都不命中 → **首次即断**：planner 的
    「附校验失败提示再试」与流式的截断重试分支全部成为死代码（截断还会把
    整段回复判失败、计入失败数）。
    """
    pass


class LLMCallTimeout(RuntimeError):
    """原生降级路径的**总耗时熔断**（2026-10-13，P1-2）。

    ag2 的 generate_oai_reply 链路没有超时参数——上游 TCP 半开时群聊线程会永久
    阻塞，看门狗只能置 cancel 标志、无法中断阻塞调用。此异常表示「已等满
    _NATIVE_CALL_TIMEOUT 仍未返回」，属**不可重试**（时间已经耗掉了）。
    """
    pass


import threading as _thr_mod
_ABANDONED_THREADS = 0
_ABANDONED_LOCK = _thr_mod.Lock()


def _call_with_timeout(fn, timeout: float, *args, **kwargs):
    """在工作线程里跑 fn，超过 timeout 抛 LLMCallTimeout（daemon 线程，不阻退出）。

    ⚠️ 超时后无法真正杀死已阻塞的调用：被遗弃的 daemon 线程会在自身 socket
    超时/进程退出时结束。这是「让会话能继续推进」的兜底，不是精确取消。
    """
    import queue as _queue
    import threading as _threading
    box = _queue.Queue(maxsize=1)

    def _target():
        try:
            box.put((True, fn(*args, **kwargs)))
        except BaseException as e:          # noqa: BLE001 —— 原样回传给调用方
            box.put((False, e))

    t = _threading.Thread(target=_target, daemon=True, name="llm-native-call")
    t.start()
    try:
        ok, val = box.get(timeout=timeout)
    except _queue.Empty:
        # 2026-11-29（CORE-7 修复）：超时会遗弃一条仍在阻塞 socket 里的 daemon
        # 线程（无法被杀）。上游 TCP 半开时可反复累积到 ulimit。这里加累计计数
        # 与告警，让「遗弃线程在涨」可见——真正的根治需要在 SDK 层给原生调用
        # 传 timeout，属已知取舍（见函数 docstring）。
        global _ABANDONED_THREADS
        with _ABANDONED_LOCK:
            _ABANDONED_THREADS += 1
            _n = _ABANDONED_THREADS
        if _n <= 5 or _n % 50 == 0:
            import logging as _logging
            _logging.getLogger("chat_engine").warning(
                "[LLM] 超时遗弃阻塞线程（累计 %d 条，无法回收，随 socket 超时自行结束）", _n)
        raise LLMCallTimeout(f"LLM 调用超时（>{timeout:.0f}s 无响应，已放弃等待）")
    if ok:
        return val
    raise val


def is_retryable_error(err) -> bool:
    """判断错误是否值得重试。

    P1 修复：优先按异常类型判断（openai 瞬时错误 / httpx 网络超时），再兜底关键字匹配；
    避免 "connection"/"500" 等过宽子串把业务错误误判为可重试。
    2026-10-06：新增 LLMRetryableError（本地判定的可重试错误）。
    """
    if err is None:
        return False
    if isinstance(err, LLMRetryableError):
        return True
    # 2026-10-13（P1-2）：总耗时熔断不是「瞬时故障」——消息里带「超时」会被下面的
    # 关键字兜底判成可重试，从而再等 300s × 3 次。必须显式排除。
    if isinstance(err, LLMCallTimeout):
        return False

    import openai
    try:
        import httpx
    except Exception:
        httpx = None

    # 1) openai SDK 已分类的瞬时错误
    if isinstance(err, openai.APIError):
        # 显式可重试子类
        if isinstance(err, (openai.RateLimitError, openai.InternalServerError,
                            openai.APIConnectionError, openai.APITimeoutError)):
            return True
        code = getattr(err, "code", None)
        return code in ("rate_limit", "server_error", "timeout",
                        "temporarily_unavailable", "service_unavailable")

    # 2) httpx 网络/超时错误
    if httpx and isinstance(err, (httpx.TimeoutException, httpx.ConnectError,
                                  httpx.NetworkError, httpx.RemoteProtocolError)):
        return True

    # 3) 兜底：仅保留明确表达瞬时故障的关键字，避免过宽匹配
    msg = str(err).lower()
    markers = (
        "429", "rate limit", "too many requests", "concurrency",
        "503", "502", "504",
        "限流", "请求过多", "请求频繁", "服务繁忙", "overloaded", "busy",
        "timeout", "timed out", "超时", "繁忙", "稍后再试",
    )
    return any(m in msg for m in markers)


# 2026-10-13（P1-2）：原生降级路径的单次总耗时上限（秒）。流式路径有
# _stream_timeout() 兜底，原生路径此前**完全没有超时**——取 300s（约为流式
# read 超时的数倍，慢模型也够用），超时即熔断跳过该成员，会话继续推进。
_NATIVE_CALL_TIMEOUT = 300.0


def make_agent_safe(agent, on_failure, sleep_fn=time.sleep, should_cancel=None):
    """包装 Agent.generate_reply：指数退避重试（1s/3s/8s）+ 单次总耗时熔断。

    重试仍失败 → 调用 on_failure(name, error) 并返回占位消息（群聊继续，绝不外抛导致整线崩溃）。
    占位消息由 server 的 append 回调识别（FAIL_PREFIX），不进入正常消息流。
    should_cancel() 返回 True 时立即短路（P0-8：stop 后不再发起新的 LLM 调用）。
    """
    original = agent.generate_reply

    def safe_generate(*args, **kwargs):
        if should_cancel and should_cancel():
            on_failure(agent.name, RuntimeError("用户已终止会话"))
            return f"{FAIL_PREFIX}{agent.name} 本轮已取消"
        last_err = None
        for attempt in range(4):  # 初始 + 重试 3 次（间隔 1s/3s/8s）
            try:
                # 2026-10-13（P1-2）：加总耗时熔断（见 _NATIVE_CALL_TIMEOUT）
                return _call_with_timeout(original, _NATIVE_CALL_TIMEOUT, *args, **kwargs)
            except LLMCallTimeout as e:
                # 熔断不重试（时间已耗掉）：记失败并跳过该成员
                last_err = e
                _logger.warning("%s 原生调用超时熔断（>%.0fs），本轮已跳过",
                              agent.name, _NATIVE_CALL_TIMEOUT)
                break
            except Exception as e:
                last_err = e
                if should_cancel and should_cancel():
                    break
                if not is_retryable_error(e) or attempt >= 3:
                    break
                sleep_fn(RETRY_BACKOFF[attempt])
        on_failure(agent.name, last_err)
        err_code = classify_llm_error(last_err)
        return f"{FAIL_PREFIX}{agent.name} 本轮暂时不可用，已跳过（{err_code}）"

    agent.generate_reply = safe_generate
    return agent


# ===== 历史摘要（继续会话时注入）=====

def build_history_summary(history: list[dict], max_chars: int = 1500) -> str:
    """确定性历史摘要（零 LLM 调用），复用 agent_prune 的语义摘要策略：
    保留头部 + 近期消息，中间部分提取决策句压缩。
    history: [{name, content}, ...]，按时间顺序。"""
    if not history:
        return ""
    try:
        from agent_prune.strategies import SemanticSummaryStrategy
        msgs = [{"role": "user" if m.get("speaker") in ("user", "user_proxy") else "assistant",
                 "content": f"[{m.get('display_name') or m.get('name', '?')}]: {str(m.get('content', ''))}"}
                for m in history]
        strat = SemanticSummaryStrategy(keep_recent=6, keep_first=2)
        pruned = strat.prune(msgs, max_tokens=0, system_message="")
        parts = []
        for p in pruned:
            c = str(p.get("content", "")).strip()
            if c:
                parts.append(c if p.get("role") != "system" else f"({c})")
        return "\n".join(parts)[:max_chars]
    except Exception:
        # 降级：直接取头尾
        parts = []
        for m in history[:2]:
            parts.append(f"[{m.get('name', '?')}]: {str(m.get('content', ''))[:150]}")
        if len(history) > 8:
            parts.append(f"（省略 {len(history) - 8} 条中间消息）")
        for m in history[-6:]:
            parts.append(f"[{m.get('name', '?')}]: {str(m.get('content', ''))[:150]}")
        return "\n".join(parts)[:max_chars]


def now_hms() -> str:
    return time.strftime("%H:%M:%S")
