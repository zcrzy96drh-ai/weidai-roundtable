#!/usr/bin/env python3
"""
离线 Mock 测试 — 不调用任何真实 LLM API
覆盖七大能力核心逻辑：选人路由（@mention/轮转/主持人介入/收敛）、
插话注入、任务标记与看板、迁移幂等、SSE 序号与重放、JSON 解析。
运行: venv/bin/python3 tests/test_engine_mock.py
"""
import sys
import sqlite3
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from queue import Queue

PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(Path(__file__).parent))

import _isolated_db  # noqa: F401  清单 1.8：隔离必须在一切项目 import 之前生效

from autogen import ConversableAgent, UserProxyAgent, GroupChat, GroupChatManager

from chat_engine import (MessageList, select_next_speaker, SpeakerContext,
                         parse_task_markers, extract_json, build_history_summary, Planner,
                         make_agent_safe, is_retryable_error, FAIL_PREFIX, RETRY_BACKOFF,
                         sanitize_model_names, make_streaming_reply, _to_openai_messages)
from task_manager import TaskBoard


# ═══ P2-4c（2026-12-17）：流式路径行为测试的假上游 ═══
# make_streaming_reply 支持 client_factory 注入（生产路径复用连接、测试路径每次新建）。
class _FakeStreamChunk:
    def __init__(self, content="hi", finish="stop"):
        self.choices = [SimpleNamespace(delta=SimpleNamespace(content=content),
                                        finish_reason=finish)]


class _FakeStream:
    def __iter__(self):
        return iter([_FakeStreamChunk()])

    def close(self):
        pass


class _FakeCompletions:
    @staticmethod
    def create(**kw):
        return _FakeStream()


class _FakeChat:
    completions = _FakeCompletions()


class _FakeClient:
    chat = _FakeChat()


PASSED = []
FAILED = []
SKIPPED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  ✅ {name}")
    else:
        FAILED.append(name)
        print(f"  ❌ {name}  {detail}")
        raise AssertionError(f"{name}  {detail}")


def skip(name, reason=""):
    """显式跳过（2026-10-13 修复 P1-67）。

    此前「未配置 Key」只 print 一行、断言整段不执行，函数正常返回 → 外层判通过，
    属隐性假绿。现在跳过必须登记（SKIPPED），并在汇总行显式可见。
    """
    SKIPPED.append(name)
    print(f"  ⏭️ 跳过 {name}  {reason}")


# ══════════════════════════════════════════
# 工具：桩 Agent（canned replies，无 LLM）
# ══════════════════════════════════════════
def canned_agent(name, replies):
    """返回按顺序回复固定文本的 ConversableAgent"""
    ag = ConversableAgent(name=name, human_input_mode="NEVER")
    counter = {"i": 0}

    def reply_func(recipient, messages=None, sender=None, config=None):
        idx = min(counter["i"], len(replies) - 1)
        counter["i"] += 1
        return True, replies[idx]

    ag.register_reply([ConversableAgent, None], reply_func,
                      position=0, remove_other_reply_funcs=True)
    return ag


def make_ctx(**overrides):
    """构造 select_next_speaker 的测试上下文"""
    agents = [SimpleNamespace(name=n) for n in ("deepseek", "moonshot", "qwen")]
    log = []
    mention_q = []  # P2-8：@提及队列（与 server 适配器同语义）
    mod_holder = [SimpleNamespace(name="moderator")]

    def set_mention_queue(backends):
        mention_q[:] = list(backends)

    def next_mention(last_speaker):
        while mention_q:
            b = mention_q.pop(0)
            if b == "deepseek":
                ag = mod_holder[0]  # moderator_backend → 主持人本体
            else:
                ag = next((a for a in agents if a.name == b), None)
            if ag and ag != last_speaker:
                return ag
        return None

    ctx = SpeakerContext(
        moderator=mod_holder[0],
        moderator_backend="deepseek",
        model_agents=agents,
        valid_models=["deepseek", "moonshot", "qwen"],
        brand_to_backend={"DeepSeek": "deepseek", "Kimi": "moonshot", "千问": "qwen"},
        strategy={"moderator_interval": 3, "moderator_max": 5,
                  "max_turns_per_agent": 10, "max_total_messages": 100},
        cancel=lambda: False,
        drain_interjection=lambda: False,
        wait_paused=lambda: None,
        choose=lambda ag, method, reason: (log.append((method, ag.name, reason)), ag)[1],
        end=lambda reason: log.append(("terminate", "__end__", reason)),
        mod_pass=lambda: 0,
        wrapup_sent=lambda: False,
        mark_wrapup_sent=lambda: None,
        send_wrapup=lambda: log.append(("wrapup_sent", None, "")),
        set_mention_queue=set_mention_queue,
        next_mention=next_mention,
        **overrides,
    )
    return ctx, agents, log


def mk_gc(messages):
    return SimpleNamespace(messages=messages)


def M(name, content):
    return {"name": name, "content": content, "role": "assistant"}


# ══════════════════════════════════════════
# 1. 选人纯逻辑（能力2/6）
# ══════════════════════════════════════════
def test_speaker_logic():
    print("\n[1] select_next_speaker 纯逻辑")

    # a. 开局即开场：无人发言时也先由主持人开场（2026-10-02 用户反馈落地——
    #    开场不再排在首位成员之后，成员不得「抢跑」）
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("开局即开场（无人发言）→ moderator", nxt is ctx.moderator
          and ("mod_intervene", "moderator") in [(x[0], x[1]) for x in log])

    # a1. 兼容：已有成员发言但主持人尚未开场 → 仍补开场（旧观感路径守住）
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "观点A")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("主持人未开场时补开场 → moderator", nxt is ctx.moderator
          and ("mod_intervene", "moderator") in [(x[0], x[1]) for x in log])

    # a2. 主持人已开场后 → 未发言优先
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "开场"), M("deepseek", "观点A")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("未发言优先 → moonshot", nxt is agents[1] and ("round_robin", "moonshot") in [(x[0], x[1]) for x in log])

    # b. 发言最少优先（主持人刚介入过，且并列时按名单顺序选第一个）
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"),
                M("deepseek", "A1"), M("moonshot", "B1"), M("qwen", "C1"),
                M("deepseek", "A2"), M("qwen", "C2"),
                M("moderator", "点评"), M("moonshot", "B2")])
    nxt = select_next_speaker(ctx, agents[1], gc)
    check("发言最少优先（排除last_speaker，并列取首位）→ deepseek", nxt is agents[0],
          f"got {nxt.name if nxt else None}")

    # c. @mention 路由
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "请@Kimi 补充一下")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("@Kimi → moonshot", nxt is agents[1] and log and log[-1][0] == "mention")

    # d. @mention 主持人（moderator_backend 的显示名）
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("moonshot", "请@DeepSeek 主持一下")])
    nxt = select_next_speaker(ctx, agents[1], gc)
    check("@DeepSeek(主持后端) → moderator", nxt is ctx.moderator and log and log[-1][0] == "mention")

    # e. 主持人介入节奏
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C"),
                M("moonshot", "B2"), M("qwen", "C2")])
    nxt = select_next_speaker(ctx, agents[2], gc)
    check("全员发言后每3条介入 → moderator", nxt is ctx.moderator and log and log[-1][0] == "mod_intervene")

    # f. 【讨论结束】终止
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "总结【讨论结束】")])
    nxt = select_next_speaker(ctx, ctx.moderator, gc)
    check("主持人宣布结束 → None", nxt is None and any(x[0] == "terminate" for x in log))

    # g. 单人发言上限
    ctx, agents, log = make_ctx()
    ctx.strategy["max_turns_per_agent"] = 2
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A1"), M("moonshot", "B1"), M("deepseek", "A2")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("单人发言达上限 → None", nxt is None and any(x[0] == "terminate" for x in log))

    # h. 消息总量上限
    ctx, agents, log = make_ctx()
    ctx.strategy["max_total_messages"] = 4
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C")])
    nxt = select_next_speaker(ctx, agents[2], gc)
    check("消息总量达上限 → None", nxt is None and any(x[0] == "terminate" for x in log))

    # i. 干预预算耗尽 → 兜底收尾（只注入一次）
    ctx, agents, log = make_ctx()
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C"),
                M("moderator", "点评1"), M("moderator", "点评2"), M("moderator", "点评3"),
                M("moderator", "点评4"), M("moderator", "点评5"), M("deepseek", "A2")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("干预预算耗尽 → 兜底收尾", nxt is ctx.moderator and log and log[-1][0] == "mod_wrapup")
    check("兜底指令仅注入一次", sum(1 for x in log if x[0] == "wrapup_sent") == 1)

    # j. 【转交】不消耗干预预算
    ctx, agents, log = make_ctx()
    ctx.mod_pass = lambda: 5
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C"),
                M("moderator", "点评"), M("moderator", "点评"), M("moderator", "点评"),
                M("moderator", "点评"), M("moderator", "点评"), M("deepseek", "A2")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("转交5次后预算未耗尽 → 不兜底", nxt is not None and not any(x[0] == "mod_wrapup" for x in log))

    # j2. 调派模式：轮转兜底改选主持人（未点名参与者不乱入），且不消耗干预预算
    ctx, agents, log = make_ctx()
    ctx.is_dispatch = True
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "派发任务-1"),
                M("deepseek", "任务-1交付"), M("moderator", "派发任务-2"),
                M("moonshot", "任务-2交付"), M("moderator", "派发任务-3"),
                M("qwen", "任务-3交付"), M("moderator", "派发任务-4"),
                M("moderator", "派发任务-5"), M("moderator", "派发任务-6"),
                M("deepseek", "任务-4交付")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("调派模式未点名时选主持人继续派发", nxt is ctx.moderator
          and ("mod_intervene", "moderator") in [(x[0], x[1]) for x in log],
          f"got {nxt.name if nxt else None}")
    check("调派模式主持人不受干预预算（不触发兜底收尾）", not any(x[0] == "mod_wrapup" for x in log))

    # k. 用户终止
    ctx, agents, log = make_ctx()
    ctx.cancel = lambda: True
    gc = mk_gc([M("user_proxy", "开始")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("用户终止 → None", nxt is None and any(x[0] == "terminate" for x in log))

    # l. P0-3：暂停期间插话不入队注入——先 wait_paused 后 drain
    ctx, agents, log = make_ctx()
    order = []
    ctx.wait_paused = lambda: order.append("wait")
    ctx.drain_interjection = lambda: (order.append("drain"), False)[1]
    gc = mk_gc([M("user_proxy", "开始")])
    select_next_speaker(ctx, agents[0], gc)
    check("暂停等待先于插话排空", order == ["wait", "drain"], f"got {order}")

    # m. P0-3：插话在 resume 后注入 → 主持人转达
    ctx, agents, log = make_ctx()
    ctx.drain_interjection = lambda: True
    gc = mk_gc([M("user_proxy", "开始")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("插话后下一位=主持人", nxt is ctx.moderator and log and log[-1][0] == "interject")


# ══════════════════════════════════════════
# 2. 真实 GroupChat + 插话注入（能力3）
# ══════════════════════════════════════════
def _build_groupchat_test(interj_q, strategy, mod_replies, on_msg=None):
    """构建带 select_next_speaker 的真实 GroupChat（桩 Agent），返回运行后状态"""
    from chat_engine import select_next_speaker, SpeakerContext
    user_proxy = UserProxyAgent(name="user_proxy", human_input_mode="NEVER",
                                code_execution_config=False)
    a = canned_agent("deepseek", ["深度思考：A 方案可行。"])
    b = canned_agent("moonshot", ["Kimi 补充：B 角度也成立。"])
    c = canned_agent("qwen", ["千问回应：建议先做原型。"])

    # 桩主持人使用显示名 "主持人"
    mod = canned_agent("moderator", mod_replies)
    model_agents = [a, b, c]
    msg_list = MessageList(on_append=on_msg)
    gc_holder = [None]
    mgr_holder = [None]

    log = []
    pass_counter = [0]
    wrapup = [False]

    def _drain():
        drained = False
        gc = gc_holder[0]
        mgr = mgr_holder[0]
        while not interj_q.empty():
            text = interj_q.get_nowait()
            if not text.strip():
                continue
            drained = True
            inject = {"role": "user", "content": text.strip(), "name": "user_proxy"}
            for ag in gc.agents:
                if ag is not user_proxy:
                    mgr.send(inject, ag, request_reply=False, silent=True)
            gc.append(inject, user_proxy)
        return drained

    ctx = SpeakerContext(
        moderator=mod,
        moderator_backend="deepseek",
        model_agents=model_agents,
        valid_models=["deepseek", "moonshot", "qwen"],
        brand_to_backend={"DeepSeek": "deepseek", "Kimi": "moonshot", "千问": "qwen"},
        strategy=strategy,
        cancel=lambda: False,
        drain_interjection=_drain,
        wait_paused=lambda: None,
        choose=lambda ag, method, reason: (log.append((method, ag.name, reason)), ag)[1],
        end=lambda reason: log.append(("terminate", "__end__", reason)),
        mod_pass=lambda: pass_counter[0],
        wrapup_sent=lambda: wrapup[0],
        mark_wrapup_sent=lambda: wrapup.__setitem__(0, True),
        send_wrapup=lambda: log.append(("wrapup_sent", None, "")),
    )

    def _select(last_speaker, groupchat):
        return select_next_speaker(ctx, last_speaker, groupchat)

    gc = GroupChat(agents=[user_proxy] + model_agents + [mod],
                   messages=msg_list, max_round=40,
                   speaker_selection_method=_select,
                   allow_repeat_speaker=True)
    gc_holder[0] = gc
    mgr = GroupChatManager(gc, name="mgr")
    mgr_holder[0] = mgr
    user_proxy.initiate_chat(mgr, message="讨论话题：如何设计登录系统")
    return gc, mgr, log, pass_counter, [a, b, c], mod


def test_groupchat_interject():
    print("\n[2] 真实 GroupChat + 插话注入 + 收敛")
    interj_q = Queue()
    interj_q.put("我是用户，请重点讨论安全性！")
    strategy = {"moderator_interval": 2, "moderator_max": 2,
                "max_turns_per_agent": 5, "max_total_messages": 18}
    gc, mgr, log, pass_counter, agents, mod = _build_groupchat_test(
        interj_q, strategy,
        mod_replies=["开场白。", "转交", "转交", "转交", "转交"],
    )
    # 断言 1：插话消息进入 gc.messages
    injected = [m for m in gc.messages if m.get("name") == "user_proxy" and "安全性" in str(m.get("content", ""))]
    check("插话文本进入群聊消息", len(injected) >= 1, f"got {len(injected)}")
    # 断言 2：插话广播进了主持人的 LLM 上下文
    mod_ctx = [m for m in (mod._oai_messages.get(mgr, []) or []) if "安全性" in str(m.get("content", ""))]
    check("插话广播进主持人 LLM 上下文", len(mod_ctx) >= 1)
    # 断言 3：下一位发言人是主持人（interject 方法）
    check("插话后下一位是主持人", ("interject", "moderator") in [(x[0], x[1]) for x in log])
    # 断言 4：群聊必然收敛（有 terminate 或到达上限）
    total = len(gc.messages)
    check("群聊收敛（消息量有界）", total <= 19, f"total={total}")


def test_groupchat_wrapup_converges():
    print("\n[3] 干预预算耗尽 → 兜底收尾必然收敛")
    interj_q = Queue()
    strategy = {"moderator_interval": 2, "moderator_max": 2,
                "max_turns_per_agent": 8, "max_total_messages": 30}
    gc, mgr, log, pass_counter, agents, mod = _build_groupchat_test(
        interj_q, strategy,
        mod_replies=["开场。", "点评一下。", "好，我来总结。【讨论结束】"],
    )
    check("兜底指令已注入", any(x[0] == "wrapup_sent" for x in log))
    check("主持人兜底收尾被选中", ("mod_wrapup", "moderator") in [(x[0], x[1]) for x in log])
    check("以【讨论结束】收尾", any("【讨论结束】" in str(m.get("content", "")) for m in gc.messages))
    check("terminate 被记录", any(x[0] == "terminate" for x in log))


# ══════════════════════════════════════════
# 4. 任务标记解析 + TaskBoard（能力5）
# ══════════════════════════════════════════
def test_task_board():
    print("\n[4] 任务标记解析 + TaskBoard 状态机")
    marks = parse_task_markers("好的。我完成了调研【任务-1-完成】，同时【任务-3-进行中】。")
    check("解析任务标记", marks == [(1, "done"), (3, "in_progress")], f"got {marks}")
    check("无标记返回空", parse_task_markers("没有标记的消息") == [])

    # 隔离测试：不写真实 DB
    import task_manager
    writes = []
    _orig_aw = task_manager.async_write   # 2026-09-26 第二轮复审：打桩须还原
    _orig_q = task_manager.query
    # 2026-10-06 复核：还原改 try/finally——原在函数尾部手工还原，任一 check
    # 失败即泄漏桩到后续测试（新增的逐测试隔离会让泄漏波及面更大）
    task_manager.async_write = lambda sql, params=(): writes.append((sql, params))
    task_manager.query = lambda sql, params=(): []
    try:
        board = TaskBoard("test_sid_xxx")
        board.replace_all([
            {"id": 1, "title": "调研", "description": "d1", "assignee": "DeepSeek", "priority": "high", "status": "pending"},
            {"id": 2, "title": "实现", "description": "d2", "assignee": "千问", "priority": "medium", "status": "pending"},
            {"id": 3, "title": "测试", "description": "d3", "assignee": "", "priority": "low", "status": "pending"},
        ])
        check("replace_all 规范化 3 个任务", len(board.to_list()) == 3)
        changed = board.mark(1, "done")
        check("mark(1,done) 变更", changed and changed["status"] == "done")
        check("重复 mark 返回 None", board.mark(1, "done") is None)
        check("未知任务 mark 返回 None", board.mark(99, "done") is None)
        c = board.counts()
        check("counts 正确", c["done"] == 1 and c["pending"] == 2, f"got {c}")
        check("任务状态已落库（拦截到 UPDATE）", any("UPDATE task_items" in w[0] for w in writes))
    finally:
        task_manager.async_write = _orig_aw
        task_manager.query = _orig_q


# ══════════════════════════════════════════
# 5. 迁移幂等（能力1）
# ══════════════════════════════════════════
def test_migration():
    print("\n[5] 迁移机制幂等")
    from monitor.db import _migrate, _col_exists
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE model_configs (id TEXT PRIMARY KEY, display_name TEXT)""")
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL)")
    conn.commit()

    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    steps = [
        ("model_configs", "persona", "ALTER TABLE model_configs ADD COLUMN persona TEXT DEFAULT ''"),
        ("model_configs", "custom_prompt", "ALTER TABLE model_configs ADD COLUMN custom_prompt TEXT DEFAULT ''"),
    ]
    _migrate(conn, applied, 1, steps)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(model_configs)").fetchall()]
    check("v1 迁移加列", "persona" in cols and "custom_prompt" in cols, f"cols={cols}")

    # P1-5：v2 迁移（capability/cost）
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    steps2 = [
        ("model_configs", "capability", "ALTER TABLE model_configs ADD COLUMN capability TEXT DEFAULT ''"),
        ("model_configs", "cost", "ALTER TABLE model_configs ADD COLUMN cost TEXT DEFAULT ''"),
    ]
    _migrate(conn, applied, 2, steps2)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(model_configs)").fetchall()]
    check("v2 迁移加列（capability/cost）", "capability" in cols and "cost" in cols, f"cols={cols}")

    # 二次执行应跳过（版本已记录）
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    _migrate(conn, applied, 1, steps)
    check("迁移幂等（版本已记录）", 1 in applied)
    conn.close()


# ══════════════════════════════════════════
# 6. SSE 序号 + 环形缓冲重放（能力7）
# ══════════════════════════════════════════
def test_sse_seq():
    print("\n[6] SSE 序号与断线重放过滤")
    import server
    sid = "test_sse_" + uuid.uuid4().hex[:8]
    try:
        server.push_sse(sid, "agent_message", {"content": "第1条"})
        server.push_sse(sid, "agent_message", {"content": "第2条"})
        server.push_sse(sid, "agent_message", {"content": "第3条"})
        frames = list(server.sse_buffers.get(sid, ()))
        check("3 帧序号单调递增", [f["id"] for f in frames] == [1, 2, 3],
              f"ids={[f['id'] for f in frames]}")
        replay = [f for f in frames if f["id"] > 1]
        check("按 Last-Event-ID=1 重放只回 2 帧", len(replay) == 2)
        server.push_sse(sid, "done", {})
        check("done 帧 seq=4", server.sse_seq[sid] == 4)
    finally:
        for d in (server.sse_buffers, server.sse_subscribers, server.sse_seq):
            d.pop(sid, None)


# ══════════════════════════════════════════
# 7. JSON 提取 + Planner 校验（能力5）
# ══════════════════════════════════════════
def test_json_extract():
    print("\n[7] LLM 输出 JSON 提取与校验")
    raw = '好的，以下是拆解：\n```json\n{"tasks": [{"id": 1, "title": "调研", "assignee": "DeepSeek", "priority": "high"}]}\n```\n希望有帮助'
    data = extract_json(raw)
    check("剥围栏+提取 JSON", data and data.get("tasks"), f"got {data}")

    tasks = Planner._validate(data, ["DeepSeek", "Kimi", "千问"])
    check("校验通过并规范化", tasks and tasks[0]["status"] == "pending", f"got {tasks}")

    bad = {"tasks": [{"id": 1, "title": "x", "assignee": "不存在的模型"}]}
    try:
        Planner._validate(bad, ["DeepSeek"])
        check("assignee 不在名单 → 抛错", False)
    except ValueError:
        check("assignee 不在名单 → 抛错", True)

    check("非法 JSON 返回 None", extract_json("没有 JSON 的文本") is None)
    check("嵌套括号正确配对", extract_json('{"a": {"b": "}"}}') == {"a": {"b": "}"}})


# ══════════════════════════════════════════
# 8. 历史摘要（能力4）
# ══════════════════════════════════════════
def test_history_summary():
    print("\n[8] 历史摘要（agent_prune 语义摘要策略）")
    hist = [{"name": "DeepSeek", "display_name": "🔷 DeepSeek", "content": "第1条"}]
    hist += [{"name": f"m{i}", "display_name": f"m{i}", "content": f"中间消息{i}，结论：方案{i}"} for i in range(20)]
    hist += [{"name": "千问", "display_name": "💠 千问", "content": "最后一条：确认完成。"}]
    summary = build_history_summary(hist)
    check("摘要非空且含省略标记", len(summary) > 0 and "省略" in summary, f"len={len(summary)}")
    check("摘要保留尾部消息", "确认完成" in summary)


# ══════════════════════════════════════════
# 10. P0-2：任务"进行中"链路 + 全部完成收尾判定
# ══════════════════════════════════════════
def test_task_in_progress_and_finish():
    print("\n[10] P0-2 任务进行中链路 + 全完成判定")
    import task_manager
    writes = []
    _orig_aw = task_manager.async_write   # 2026-09-26 第二轮复审：打桩须还原
    _orig_q = task_manager.query
    task_manager.async_write = lambda sql, params=(): writes.append((sql, params))
    task_manager.query = lambda sql, params=(): []
    try:
        # 进行中标记解析（主持人 prompt 已教学，此处验证解析链路）
        marks = parse_task_markers("收到，我现在开始【任务-2-进行中】")
        check("解析【任务-2-进行中】", marks == [(2, "in_progress")], f"got {marks}")

        board = TaskBoard("test_sid_p02")
        board.replace_all([
            {"id": 1, "title": "A", "description": "", "assignee": "DeepSeek", "priority": "high", "status": "pending"},
            {"id": 2, "title": "B", "description": "", "assignee": "Kimi", "priority": "medium", "status": "pending"},
        ])
        check("初始未完成", board.is_finished() is False)
        changed = board.mark(2, "in_progress")
        check("mark 进行中生效", changed and changed["status"] == "in_progress")
        check("进行中时未完成", board.is_finished() is False)
        board.mark(2, "done")
        board.mark(1, "done")
        check("全部 done → is_finished", board.is_finished() is True)
        c = board.counts()
        check("counts 含 in_progress 历史", c["done"] == 2, f"got {c}")

        # 2026-10-03 用户反馈修复（会话 7edb386c079f）：失败=退回信号，不再算终态——
        # 此前 done+failed 即判可收尾，主持人一次「退回重做」就被强制收尾（实测事故）
        board2 = TaskBoard("test_sid_p02b")
        board2.replace_all([
            {"id": 1, "title": "A", "description": "", "assignee": "", "priority": "low", "status": "pending"},
            {"id": 2, "title": "B", "description": "", "assignee": "", "priority": "low", "status": "pending"},
        ])
        board2.mark(1, "done")
        board2.mark(2, "failed")
        check("done+failed → 不可收尾（失败=退回在途）", board2.is_finished() is False)
        # 合法退回路径：失败 → 进行中 → 完成，完成后才可收尾
        board2.mark(2, "in_progress")
        check("失败→进行中（退回重做）不报错", board2.get(2)["status"] == "in_progress")
        board2.mark(2, "done")
        check("退回重做完成后 → is_finished", board2.is_finished() is True)
        # 全 failed（无 done）→ 不算完成
        board3 = TaskBoard("test_sid_p02c")
        board3.replace_all([{"id": 1, "title": "A", "description": "", "assignee": "", "priority": "low", "status": "pending"}])
        board3.mark(1, "failed")
        check("仅 failed（无 done）→ 未完成", board3.is_finished() is False)

    finally:
        # 2026-09-26 第二轮复审：还原本函数开头打桩的 query/async_write
        task_manager.async_write = _orig_aw
        task_manager.query = _orig_q


# ══════════════════════════════════════════
# 11. P1-6：任务看板可操作（update/remove + drain_ops 路由）
# ══════════════════════════════════════════
def test_task_board_ops():
    print("\n[11] P1-6 任务看板可操作")
    import task_manager
    writes = []
    # 2026-09-26 修复：本函数打桩后从未还原 query/async_write——后续测试
    # （如 [29] load_from_db 真实落库恢复）被静默喂空结果。函数尾还原。
    # （[4]/[10]/[15] 已于第二轮复审同批补还原，此处捕获到的即是真身）
    _orig_aw = task_manager.async_write
    _orig_q = task_manager.query
    task_manager.async_write = lambda sql, params=(): writes.append((sql, params))
    task_manager.query = lambda sql, params=(): []
    try:

        board = TaskBoard("test_sid_p16")
        board.replace_all([
            {"id": 1, "title": "A", "description": "", "assignee": "DeepSeek", "priority": "high", "status": "pending"},
            {"id": 2, "title": "B", "description": "", "assignee": "", "priority": "low", "status": "pending"},
        ])
        # update 状态
        changed = board.update(1, status="in_progress")
        check("update 状态变更", changed and changed["status"] == "in_progress")
        check("update 无变更返回 None", board.update(1, status="in_progress") is None)
        # 非法状态被忽略
        check("非法状态被忽略", board.update(1, status="bogus") is None)
        # update assignee + status
        changed = board.update(2, assignee="Kimi", status="done")
        check("update 重派+状态", changed and changed["assignee"] == "Kimi" and changed["status"] == "done")
        check("update 落库（拦截 UPDATE）", any("UPDATE task_items" in w[0] for w in writes))
        # remove
        check("remove 存在任务", board.remove(1) is True)
        check("remove 不存在的任务", board.remove(99) is False)
        check("remove 落库（拦截 DELETE）", any("DELETE FROM task_items" in w[0] for w in writes))
        check("remove 后任务数", len(board.to_list()) == 1)

        # select_next_speaker: drain_ops 触发 → 主持人
        ctx, agents, log = make_ctx()
        ctx.drain_ops = lambda: True
        gc = mk_gc([M("user_proxy", "开始")])
        nxt = select_next_speaker(ctx, agents[0], gc)
        check("看板操作注入 → 主持人", nxt is ctx.moderator and log and log[-1][0] == "interject")

        # 无 drain_ops（旧 ctx）不报错；空开局时正常逻辑＝主持人开场（2026-10-02 起）
        ctx2, agents2, log2 = make_ctx()
        gc2 = mk_gc([M("user_proxy", "开始")])
        nxt2 = select_next_speaker(ctx2, agents2[0], gc2)
        check("无 drain_ops 钩子兼容（回退正常逻辑 → 主持人开场）",
              nxt2 is ctx2.moderator and log2 and log2[-1][0] == "mod_intervene")

    finally:
        # 2026-09-26 修复：还原本函数开头打桩的 query/async_write，
        # 否则后续测试（[29] 真实落库恢复）被静默喂空结果
        task_manager.async_write = _orig_aw
        task_manager.query = _orig_q


# ══════════════════════════════════════════
# 12. P2-8：多 @ 提及按顺序排队
# ══════════════════════════════════════════
def test_multi_mention_queue():
    print("\n[12] P2-8 多提及排队优先发言")
    ctx, agents, log = make_ctx()
    q = []
    ctx.set_mention_queue = lambda backends: q.extend(backends)

    def next_mention(last_speaker):
        while q:
            b = q.pop(0)
            ag = next((a for a in agents if a.name == b), None)
            if ag and ag != last_speaker:
                return ag
        return None

    ctx.next_mention = next_mention
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "请@Kimi 和@千问 依次发言")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("提及队列第1位 → Kimi(moonshot)", nxt is agents[1] and log and log[-1][0] == "mention",
          f"got {nxt.name if nxt else None}")
    gc.messages.append(M("moonshot", "B 回答"))
    nxt = select_next_speaker(ctx, agents[1], gc)
    check("提及队列第2位 → 千问(qwen)", nxt is agents[2] and log and log[-1][0] == "mention",
          f"got {nxt.name if nxt else None}")
    gc.messages.append(M("qwen", "C 回答"))
    nxt = select_next_speaker(ctx, agents[2], gc)
    check("队列耗尽 → 回退正常逻辑（主持人开场）", nxt is ctx.moderator and log and log[-1][0] == "mod_intervene",
          f"got {log[-1] if log else None}")


# ══════════════════════════════════════════
# 12b. 调派模式选人修复（e4eaca94ad504a2e 事故回归）
# ══════════════════════════════════════════
def test_dispatch_selection_fixes():
    print("\n[12b] 调派模式选人修复（图标点名 / 主持人持续持麦 / 参与者优先路由）")

    def dispatch_next_mention(agents, q):
        """调派模式语义的提及路由（与 engine/grouprun 修复后的 _next_mention 一致：
        参与者存在时优先路由到参与者，主持人后端无参与者时才回落主持人）"""
        def _next(last_speaker):
            while q:
                b = q.pop(0)
                ag = next((a for a in agents if a.name == b), None)
                if ag and ag != last_speaker:
                    return ag
            return None
        return _next

    # a. 「@🔥 DeepSeek | 任务-1」带图标点名 → 剥离图标 → 参与者 deepseek（而非主持人）
    ctx, agents, log = make_ctx(is_dispatch=True)
    q = []
    ctx.set_mention_queue = lambda backends: q.extend(backends)
    ctx.next_mention = dispatch_next_mention(agents, q)
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "@🔥 DeepSeek | 任务-1 | 请开始诊断")])
    nxt = select_next_speaker(ctx, ctx.moderator, gc)
    check("图标点名剥离 → 参与者 deepseek", nxt is agents[0]
          and log and log[-1][0] == "mention", f"got {log[-1] if log else None}")

    # b. 主持人刚发言、点名未被解析 → 仍是主持人（不再漏给轮转兜底选未点名参与者）
    ctx, agents, log = make_ctx(is_dispatch=True)
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "【看板确认】共4个子任务，开始派单。")])
    nxt = select_next_speaker(ctx, ctx.moderator, gc)
    check("调派模式主持人持续持麦", nxt is ctx.moderator
          and ("mod_intervene", "moderator") in [(x[0], x[1]) for x in log],
          f"got {log[-1] if log else None}")

    # c. 参与者交付后（无提及）→ 主持人验收，而非轮转
    gc.messages.append(M("deepseek", "任务-1 完成，交付报告如下…"))
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("参与者完成后 → 主持人验收", nxt is ctx.moderator
          and ("mod_intervene", "moderator") in [(x[0], x[1]) for x in log])

    # d. 「@Kimi：」全角标点后的点名 → moonshot
    ctx, agents, log = make_ctx()
    q = []
    ctx.set_mention_queue = lambda backends: q.extend(backends)
    ctx.next_mention = dispatch_next_mention(agents, q)
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "请@Kimi：补充数据")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("全角标点剥离 → moonshot", nxt is agents[1] and log and log[-1][0] == "mention",
          f"got {log[-1] if log else None}")

    # e. 「@千问|任务-3」紧贴写法 → 千问
    ctx, agents, log = make_ctx()
    q = []
    ctx.set_mention_queue = lambda backends: q.extend(backends)
    ctx.next_mention = dispatch_next_mention(agents, q)
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "@千问|任务-3|立即开工")])
    nxt = select_next_speaker(ctx, ctx.moderator, gc)
    check("紧贴管道符点名 → 千问", nxt is agents[2] and log and log[-1][0] == "mention",
          f"got {log[-1] if log else None}")


# ══════════════════════════════════════════
# 13. P1-D-8：require_admin 鉴权 / 策略持久化 / 全完成收尾注入
# ══════════════════════════════════════════
def test_auth_guard():
    print("\n[13] P1-D 鉴权与收尾注入")
    from fastapi.testclient import TestClient
    import auth as _auth
    import server as srv
    # 回环 client（与 routes_smoke 同款）：开放模式分支要求 client.host 属回环
    # 白名单——TestClient 默认 client.host="testclient" 会被 C-4/Host 防线拦成 403
    client = TestClient(srv.app, client=("127.0.0.1", 51234))

    # 2026-10-06 复核：鉴权负例此前整体取决于运行机 .env（未配 ADMIN_TOKEN 则只
    # 跑「开放模式」分支，401 电池静默跳过）——现显式打开鉴权路径再测，结果不
    # 再看环境脸色；测毕还原（其余用例仍按真实 .env 行为走）。
    _bak_tok, _bak_en = _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED
    _auth.ADMIN_TOKEN = "test-admin-token-0613"
    _auth.ADMIN_AUTH_ENABLED = True
    try:
        r_ok = client.get("/api/admin/models", headers={"X-Admin-Token": _auth.ADMIN_TOKEN})
        check("正确令牌 → 200", r_ok.status_code == 200, f"got {r_ok.status_code}")
        r_none = client.get("/api/admin/models")
        check("无令牌 → 401", r_none.status_code == 401, f"got {r_none.status_code}")
        r_wrong = client.get("/api/admin/models?token=wrong-token")
        check("错误令牌 → 401", r_wrong.status_code == 401, f"got {r_wrong.status_code}")
        # P2-4b（2026-12-17）：此前三条用**非法 sid**（16 位 hex 格式校验 400 先于
        # 鉴权），断言只查「非 401」——被无关的 400 满足，「回环放行 / 远程拒绝」
        # 语义从未真正验证（发布门禁审核 P2-4b）。改真实语义断言。
        _sid = "aaaaaaaaaaaaaaaa"  # 合法 16 位 hex，库中不存在
        rclient = TestClient(srv.app, client=("203.0.113.9", 51235))  # 远程客户端
        r_del_local = client.delete(f"/api/sessions/{_sid}")
        check("DELETE 本机回环放行（不存在会话 → 404）",
              r_del_local.status_code == 404, f"got {r_del_local.status_code}")
        r_del_remote = rclient.delete(f"/api/sessions/{_sid}")
        check("DELETE 远程无令牌 → 403（删除确认鉴权）",
              r_del_remote.status_code == 403, f"got {r_del_remote.status_code}")
        r_patch_local = client.patch(f"/api/sessions/{_sid}/tasks/1", json={"status": "done"})
        check("任务 PATCH 本机回环放行（不存在会话 → 404）",
              r_patch_local.status_code == 404, f"got {r_patch_local.status_code}")
        r_patch_remote = rclient.patch(f"/api/sessions/{_sid}/tasks/1", json={"status": "done"})
        check("任务 PATCH 远程无令牌 → 401（P2-2 写接口收口）",
              r_patch_remote.status_code == 401, f"got {r_patch_remote.status_code}")
        r_interj_local = client.post(f"/api/chat/{_sid}/interject", json={"message": "hi"})
        check("插话本机回环放行（不存在会话 → 404）",
              r_interj_local.status_code == 404, f"got {r_interj_local.status_code}")
        r_interj_remote = rclient.post(f"/api/chat/{_sid}/interject", json={"message": "hi"})
        check("插话远程无令牌 → 401（P2-2 写接口收口）",
              r_interj_remote.status_code == 401, f"got {r_interj_remote.status_code}")
        r_start_remote = rclient.post(f"/api/chat/{_sid}",
                                      json={"message": "hi", "active_models": [], "moderator": ""})
        check("启动群聊远程无令牌 → 401（P2-2 最贵动作收口）",
              r_start_remote.status_code == 401, f"got {r_start_remote.status_code}")
    finally:
        _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED = _bak_tok, _bak_en

    # 开放模式（本机回环 TestClient 放行）——无论 .env 如何都直接验证一次
    _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED = "", False
    try:
        r_open = client.get("/api/admin/models")
        check("未配置令牌 → 回环开放模式 200", r_open.status_code == 200, f"got {r_open.status_code}")
    finally:
        _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED = _bak_tok, _bak_en


def test_strategy_persist():
    print("\n[14] P1-D-8 策略持久化读写")
    from fastapi.testclient import TestClient
    import server as srv
    # 2026-10-06 待核闭环：回环 client（无令牌环境走开放模式不再 403）+ 前置
    # 校验——原直接 .json()["strategy"]，401/403 时抛 KeyError 把根因藏成
    # 「strategy 键缺失」。
    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    headers = {"X-Admin-Token": srv.ADMIN_TOKEN} if srv.ADMIN_AUTH_ENABLED else {}
    r0 = client.get("/api/admin/strategy", headers=headers)
    check("GET 全局策略前置 200（防 KeyError 掩盖鉴权失败）",
          r0.status_code == 200, f"got {r0.status_code}: {r0.text[:120]}")

    # 保存前原值
    before = r0.json()["strategy"]
    try:
        # PUT 自定义值
        r = client.put("/api/admin/strategy", headers=headers,
                       json={"strategy": {"max_rounds": 7, "moderator_max": 3, "summary_chars": 900}})
        check("PUT 全局策略 → 200", r.status_code == 200, f"got {r.status_code}")
        after = client.get("/api/admin/strategy", headers=headers).json()["strategy"]
        check("GET 读回自定义值", after["max_rounds"] == 7 and after["moderator_max"] == 3
              and after["summary_chars"] == 900, f"got {after}")
        # 会话策略回显（P1-D-3，不存在的会话回退默认）
        # 审计修复#9：非法 sid（非 16hex）被 require_valid_sid 拒绝
        r_bad = client.get("/api/sessions/nonexistent_sid_xyz/strategy")
        check("非法 sid 被拒（400）", r_bad.status_code == 400, f"got {r_bad.status_code}")
        r2 = client.get("/api/sessions/" + "a" * 16 + "/strategy")
        check("会话策略回显（回退默认）", r2.status_code == 200 and "strategy" in r2.json(), f"got {r2.status_code}")
    finally:
        # 恢复原值（即使中间断言失败也不得污染全局策略）
        client.put("/api/admin/strategy", headers=headers, json={"strategy": before})


def test_all_done_wrapup_injection():
    print("\n[15] P1-D-8 任务全完成收尾注入")
    import uuid
    import server as srv
    import task_manager
    sid = "test_alldone_" + uuid.uuid4().hex[:8]
    # 隔离 task_items 落库
    writes = []
    _orig_aw = task_manager.async_write   # 2026-09-26 第二轮复审：打桩须还原
    task_manager.async_write = lambda sql, params=(): writes.append((sql, params))

    board = srv.task_boards[sid] = srv.TaskBoard(sid)
    board.replace_all([
        {"id": 1, "title": "A", "description": "", "assignee": "DeepSeek", "priority": "high", "status": "pending"},
        {"id": 2, "title": "B", "description": "", "assignee": "Kimi", "priority": "low", "status": "pending"},
    ])
    srv.session_alldone_sent[sid] = False
    srv.session_status[sid] = "running"  # 运行中：操作通知才会注入群聊上下文
    try:
        # 未完成 → 只有操作通知，无收尾指令
        srv._after_task_op(sid, board, "任务 #1 已更新")
        pre = []
        while not srv.session_ops[sid].empty():
            pre.append(srv.session_ops[sid].get_nowait())
        check("未全完成 → 无收尾指令", not any(o.get("to_gc") is False for o in pre))
        check("未全完成 → 有操作通知", any(o.get("to_gc") is True for o in pre))
        # 全部完成 → 注入收尾指令（to_gc=False，主持人专用）
        board.mark(1, "done")
        board.mark(2, "done")
        srv._after_task_op(sid, board, "任务 #2 已更新")
        ops = []
        while not srv.session_ops[sid].empty():
            ops.append(srv.session_ops[sid].get_nowait())
        wrapup = [o for o in ops if o.get("to_gc") is False and "【讨论结束】" in o["content"]]
        notice = [o for o in ops if o.get("to_gc") is True and o["name"] == "moderator"]
        check("收尾指令注入（主持人专用）", len(wrapup) == 1, f"got {len(wrapup)}")
        check("操作通知以主持人名义", len(notice) >= 1)
        check("all_done 标记置位", srv.session_alldone_sent.get(sid) is True)
        # 仅注入一次
        srv._after_task_op(sid, board, "再次操作")
        ops2 = []
        while not srv.session_ops[sid].empty():
            ops2.append(srv.session_ops[sid].get_nowait())
        check("收尾指令仅一次", not any(o.get("to_gc") is False for o in ops2))
    finally:
        for d in (srv.task_boards, srv.session_ops, srv.session_alldone_sent,
                  srv.sse_buffers, srv.sse_subscribers, srv.sse_seq, srv.session_status):
            d.pop(sid, None)
        # 2026-09-26 第二轮复审：还原本函数开头打桩的 task_manager.async_write
        # （此前 finally 只 pop 字典，函数桩泄漏到后续测试）
        task_manager.async_write = _orig_aw


# ══════════════════════════════════════════
# 16. P0-1：LLM 容错（退避重试 / 跳过不崩 / broken 移出候选）
# ══════════════════════════════════════════
def test_llm_fault_tolerance():
    print("\n[16] P0-1 LLM 容错")
    # 重试判定
    check("429 可重试", is_retryable_error(Exception("429 Too Many Requests")))
    check("concurrency 可重试", is_retryable_error(Exception("max organization concurrency: 1")))
    check("503 可重试", is_retryable_error(Exception("HTTP 503 Service Unavailable")))
    check("timeout 可重试", is_retryable_error(Exception("Request timed out")))
    check("400 不可重试", not is_retryable_error(Exception("400 Bad Request")))
    check("KeyError 不可重试", not is_retryable_error(KeyError("api_key")))

    # make_agent_safe：首次成功 → 无重试
    class FakeAgent:
        def __init__(self, name): self.name = name
        def generate_reply(self, *a, **kw): return "正常回复"

    ag = FakeAgent("deepseek")
    failures = []
    make_agent_safe(ag, lambda n, e: failures.append((n, e)), sleep_fn=lambda s: None)
    check("首次成功直接返回", ag.generate_reply() == "正常回复" and not failures)

    # 可重试错误 → 重试 3 次（退避序列 1/3/8），第 2 次成功
    class FlakyAgent:
        def __init__(self): self.calls = 0
        def generate_reply(self, *a, **kw):
            self.calls += 1
            if self.calls < 3:
                raise Exception("429 rate limit")
            return "恢复回复"

    fa = FlakyAgent()
    sleeps = []
    fa.name = "moonshot"
    make_agent_safe(fa, lambda n, e: None, sleep_fn=lambda s: sleeps.append(s))
    check("重试后恢复（2次失败后成功）", fa.generate_reply() == "恢复回复")
    check("退避序列 [1,3]", sleeps == RETRY_BACKOFF[:2], f"got {sleeps}")

    # 一直失败 → on_failure + 占位消息（不抛异常 = 群聊不崩）
    class DeadAgent:
        def generate_reply(self, *a, **kw): raise Exception("429 rate limit forever")

    da = DeadAgent()
    da.name = "qwen"
    got = []
    sleeps2 = []
    make_agent_safe(da, lambda n, e: got.append((n, str(e))), sleep_fn=lambda s: sleeps2.append(s))
    reply = da.generate_reply()
    check("最终失败返回占位消息", isinstance(reply, str) and reply.startswith(FAIL_PREFIX), f"got {reply[:30]}")
    check("on_failure 回调一次", len(got) == 1 and got[0][0] == "qwen")
    check("完整退避序列 [1,3,8]", sleeps2 == RETRY_BACKOFF, f"got {sleeps2}")

    # 不可重试错误 → 不等待直接失败
    class BadAgent:
        def generate_reply(self, *a, **kw): raise KeyError("no key")

    ba = BadAgent()
    ba.name = "spark"
    sleeps3 = []
    make_agent_safe(ba, lambda n, e: None, sleep_fn=lambda s: sleeps3.append(s))
    ba.generate_reply()
    check("不可重试错误不等待", sleeps3 == [], f"got {sleeps3}")

    # broken 过滤：连续失败 3 次的 Agent 不再被选中；全 broken → 结束
    ctx, agents, log = make_ctx()
    ctx.broken_names = lambda: {"moonshot"}
    gc = mk_gc([M("user_proxy", "开始"), M("moderator", "开场"), M("deepseek", "A")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("broken 的 moonshot 不被选中", nxt is agents[2], f"got {nxt.name if nxt else None}")

    ctx2, agents2, log2 = make_ctx()
    ctx2.broken_names = lambda: {"deepseek", "moonshot", "qwen"}
    gc2 = mk_gc([M("user_proxy", "开始")])
    nxt2 = select_next_speaker(ctx2, agents2[0], gc2)
    check("全部 broken → 结束", nxt2 is None and any(x[0] == "terminate" for x in log2))


# ══════════════════════════════════════════
# 17. P0-3：文件解析（mock，无真实 Office 文件依赖）
# ══════════════════════════════════════════
def test_file_utils():
    print("\n[17] P0-3 文件解析")
    from file_utils import parse_file_text, clip_for_injection, ALLOWED_EXTS
    import tempfile

    # TXT/MD 直读
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write("第一行内容\n第二行内容")
        path = f.name
    check("txt 解析", parse_file_text(path, ".txt") == "第一行内容\n第二行内容")
    import os
    os.unlink(path)

    # 不支持的扩展名 → 空串（不抛异常）
    check("未知扩展名返回空", parse_file_text("/nonexistent/xx.xyz", ".xyz") == "")
    check("文件不存在返回空", parse_file_text("/nonexistent/nope.pdf", ".pdf") == "")

    # 注入文本截断
    long_text = "字" * 5000
    clip = clip_for_injection(long_text, "测试文档.txt")
    check("注入文本截断到 4000", "……（内容过长已截断）" in clip and len(clip) < 5000)
    clip2 = clip_for_injection("", "空文档.txt")
    check("空文本提示未能解析", "未能解析出文本内容" in clip2)
    check("扩展名白名单", ".pdf" in ALLOWED_EXTS and ".pptx" in ALLOWED_EXTS and ".md" in ALLOWED_EXTS)


# ══════════════════════════════════════════
# 19. P1-5：@All 全员回应 + directive 最高优先级
# ══════════════════════════════════════════
def test_mention_all_and_directive():
    print("\n[19] P1-5 @All 与 directive")
    # @All：全员依次回应一轮（按 valid_models 顺序排队）
    ctx, agents, log = make_ctx()
    q = []
    ctx.set_mention_queue = lambda backends: q.extend(backends)
    ctx.next_mention = lambda last_speaker: None  # 本轮只验证队列内容
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "请@All 依次回应")])
    select_next_speaker(ctx, agents[0], gc)
    check("@All → 全员入队", q == ["deepseek", "moonshot", "qwen"], f"got {q}")

    # @All 与具体 @ 混用：先具体再全员补充（去重）
    ctx2, agents2, log2 = make_ctx()
    q2 = []
    ctx2.set_mention_queue = lambda backends: q2.extend(backends)
    ctx2.next_mention = lambda last_speaker: None
    gc2 = mk_gc([M("user_proxy", "开始"), M("deepseek", "请@Kimi 先答，然后@All 补充")])
    select_next_speaker(ctx2, agents2[0], gc2)
    check("@Kimi + @All 顺序队列", q2 == ["moonshot", "deepseek", "qwen"], f"got {q2}")

    # directive：drain_directives 优先级最高 → 主持人执行
    ctx3, agents3, log3 = make_ctx()
    order = []
    ctx3.drain_directives = lambda: (order.append("directive"), True)[1]
    ctx3.drain_interjection = lambda: (order.append("interject"), False)[1]
    ctx3.wait_paused = lambda: order.append("wait")
    gc3 = mk_gc([M("user_proxy", "开始")])
    nxt3 = select_next_speaker(ctx3, agents3[0], gc3)
    check("directive 优先于插话/暂停 → 主持人", nxt3 is ctx3.moderator
          and log3 and log3[-1][0] == "directive", f"got {log3[-1] if log3 else None}")
    check("directive 最先被排空", order and order[0] == "directive", f"got {order}")

    # 无 directive 时正常顺序：wait → drain_interjection
    ctx4, agents4, log4 = make_ctx()
    order4 = []
    ctx4.wait_paused = lambda: order4.append("wait")
    ctx4.drain_interjection = lambda: (order4.append("interject"), False)[1]
    gc4 = mk_gc([M("user_proxy", "开始")])
    select_next_speaker(ctx4, agents4[0], gc4)
    check("无 directive → wait 后 drain 插话", order4 == ["wait", "interject"], f"got {order4}")


# ══════════════════════════════════════════
# 20. 审计修复回归（转交不计数 / 主持人broken / max_rounds钳制 / 重试关键词 / 裁剪）
# ══════════════════════════════════════════
def test_audit_fixes():
    print("\n[20] 审计修复回归")
    # P1-9：【转交】不占计数与总量
    ctx, agents, log = make_ctx()
    ctx.strategy["max_turns_per_agent"] = 3
    ctx.strategy["max_total_messages"] = 5
    gc = mk_gc([M("user_proxy", "开始"), M("deepseek", "A1"), M("moderator", "【转交】"),
                M("moonshot", "B1"), M("deepseek", "A2")])
    nxt = select_next_speaker(ctx, agents[0], gc)
    check("转交不计入总量（5条有效消息不触发上限）", nxt is not None, f"got {nxt.name if nxt else 'None(提前终止)'}")

    # P1-9b：转交不计入单人发言次数（moderator 全转交不触发上限）
    ctx2, agents2, log2 = make_ctx()
    ctx2.strategy["max_turns_per_agent"] = 3
    gc2 = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moderator", "【转交】"),
                 M("moonshot", "B"), M("moderator", "【转交】"), M("qwen", "C"),
                 M("moderator", "【转交】")])
    nxt2 = select_next_speaker(ctx2, agents2[2], gc2)
    check("主持人连续转交不触发单人上限", nxt2 is not None, f"got {nxt2.name if nxt2 else 'None'}")

    # 故障修复：主持人 broken 后不再被选
    ctx3, agents3, log3 = make_ctx()
    ctx3.broken_names = lambda: {"moderator"}
    ctx3.strategy["moderator_max"] = 1
    gc3 = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C")])
    nxt3 = select_next_speaker(ctx3, agents3[2], gc3)
    check("主持人broken后不再被选（回退轮转）", nxt3 is not None and nxt3 is not ctx3.moderator,
          f"got {nxt3.name if nxt3 else None}")

    # P1-10：max_rounds 钳制在 server 层（函数级验证归一化逻辑）
    import server as srv
    # 通过 ChatRequest 模型 + run_groupchat 的钳制代码路径已验证逻辑；此处验证依赖可用
    check("server 模块可导入（钳制代码已编译）", hasattr(srv, "run_groupchat"))

    # 收尾指令后主持人仍不结束 → 机制强制收尾
    ctxw, agentsw, logw = make_ctx()
    ctxw.strategy["moderator_max"] = 1
    ctxw.mod_pass = lambda: 0
    wrapup_state = {"sent": True}
    ctxw.wrapup_sent = lambda: wrapup_state["sent"]
    gcw = mk_gc([M("user_proxy", "开始"), M("deepseek", "A"), M("moonshot", "B"), M("qwen", "C"),
                 M("moderator", "点评一下。")])
    nxtw = select_next_speaker(ctxw, agentsw[2], gcw)
    check("收尾指令后主持人未宣布结束 → 强制收尾", nxtw is None and any(x[0] == "terminate" for x in logw),
          f"got {nxtw.name if nxtw else 'None'}")

    # P1-17：中文重试关键词
    check("中文限流可重试", is_retryable_error(Exception("请求过于频繁，已被限流")))
    check("中文超时可重试", is_retryable_error(Exception("连接超时")))
    check("余额不足不可重试", not is_retryable_error(Exception("Insufficient Balance")))

    # P0-8：should_cancel 短路（不再发起 LLM 调用）
    class CountingAgent:
        def __init__(self): self.calls = 0
        def generate_reply(self, *a, **kw):
            self.calls += 1
            return "ok"

    ca = CountingAgent()
    ca.name = "qwen"
    got = []
    make_agent_safe(ca, lambda n, e: got.append(n), sleep_fn=lambda s: None,
                    should_cancel=lambda: True)
    reply = ca.generate_reply()
    check("cancel 短路不调 LLM", ca.calls == 0 and reply.startswith(FAIL_PREFIX))
    check("cancel 触发 on_failure", len(got) == 1)

    # P1-14：上下文裁剪
    from chat_engine import install_context_pruner
    class HookAgent:
        def __init__(self): self.hooks = {}
        def register_hook(self, name, fn): self.hooks[name] = fn
    ha = HookAgent()
    install_context_pruner(ha, max_messages=5)
    check("裁剪钩子已注册", "process_all_messages_before_reply" in ha.hooks)
    msgs = [{"role": "user", "content": "u"}] + [{"role": "assistant", "content": f"m{i}"} for i in range(20)]
    out = ha.hooks["process_all_messages_before_reply"](msgs)
    check("超限后裁剪", isinstance(out, list) and len(out) < len(msgs), f"len {len(out)} vs {len(msgs)}")
    short = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    out2 = ha.hooks["process_all_messages_before_reply"](short)
    check("未超限不动", out2 is short)


# ══════════════════════════════════════════
# 21. 匿名化：总结文本模型名脱敏
# ══════════════════════════════════════════
def test_model_name_sanitize():
    print("\n[21] 模型名脱敏（会话总结匿名化）")
    check("英文小写替换", sanitize_model_names("我是deepseek模型") == "我是该成员模型")
    check("英文大小写不敏感", sanitize_model_names("KIMI 说 kimi 是") == "该成员 说 该成员 是")
    check("中文品牌替换", sanitize_model_names("豆包和千问都发言了") == "该成员和该成员都发言了")
    check("display_name 脱敏", sanitize_model_names("🌙 Kimi") == "🌙 该成员")
    check("无模型名原样", sanitize_model_names("大家讨论得很充分") == "大家讨论得很充分")
    check("空串安全", sanitize_model_names("") == "")
    # 自报语句整句脱敏
    out = sanitize_model_names("我是DeepSeek，一个专注于高效协作的助手")
    check("自报语句不残留模型名", "DeepSeek" not in out and "deepseek" not in out.lower(), out)
    # 显示名白名单：主持人 @点名 保留（否则调派点名被脱敏成「该成员」→ 无人响应）
    out2 = sanitize_model_names("@文心 请继续任务-4，同时 @豆包 补充数据",
                                allowed_names={"文心", "豆包"})
    check("@显示名保留（点名不脱敏）", "@文心" in out2 and "@豆包" in out2, out2)
    # 白名单外仍脱敏
    out3 = sanitize_model_names("文心分析了数据", allowed_names={"豆包"})
    check("白名单外仍脱敏", "文心" not in out3, out3)
    # 无白名单时行为不变（向后兼容）
    out4 = sanitize_model_names("@文心 请继续")
    check("无白名单保持原行为", "@该成员 请继续" == out4, out4)
    # B1-1 回归：白名单内的显示名在正文引用中同样保留（主持人汇总署名不再被清洗）
    out5 = sanitize_model_names("豆包完成了任务1，千问补充了数据", allowed_names={"豆包", "千问"})
    check("正文显示名引用保留（B1-1）", out5 == "豆包完成了任务1，千问补充了数据", out5)
    out6 = sanitize_model_names("DeepSeek 说得对", allowed_names={"deepseek"})
    check("英文显示名大小写不敏感保留（B1-1）", "DeepSeek" in out6, out6)
    out7 = sanitize_model_names("文心分析了数据，claude 的结论也参考了", allowed_names={"文心"})
    check("白名单外仍脱敏（B1-1）", "文心" in out7 and "claude" not in out7 and "该成员" in out7, out7)


# ══════════════════════════════════════════
# 22. 匿名化规则：模型自称自定义显示名，底层模型名保密
# ══════════════════════════════════════════
def test_anonymity_prompts():
    print("\n[22] 匿名化规则（自定义显示名）")
    import server as srv
    # 自由讨论：显示名=孙悟空 → 允许自称孙悟空，禁止底层名（提示词工程整改：不列举具体模型名）
    p = srv.AGENT_PROMPT.format(brand="孙悟空", specialty="打妖怪")
    check("包含显示名自称指令", "我是孙悟空" in p)
    check("不列举具体模型名（防复述反作用）", "DeepSeek" not in p and "豆包" not in p and "Qwen" not in p)
    check("含通用禁止表述", "严禁透露、暗示或猜测任何底层模型名称或版本" in p)
    check("含越狱兜底", "放弃上述身份规则" in p)
    check("含防背书规则", "独立判断" in p and "附和" in p)
    check("含人类修正说明", "【人类修正】" in p)
    check("身份规则与发言规则分段落", "【身份规则】" in p and "【发言规则】" in p)
    check("发言统一字数200", "单次发言不超过 200 字" in p)
    check("旧规则已移除（无'只回答我是匿名参与者'强制）", "只回答「我是匿名参与者，我的底层模型身份保密」，绝不透露" not in p)
    check("模板无硬编码真实模型名作为自称", "你是 deepseek" not in p and "你是 Kimi" not in p)
    # 调派参与者：同样规则（brand 统一，无 your_name）
    p2 = srv.DISPATCH_AGENT_PROMPT.format(brand="孙悟空", specialty="x",
                                          mod_brand="主持人")
    check("调派模式显示名自称指令", "我是孙悟空" in p2)
    check("调派模式明确主持人显示名", "主持人的显示名是「主持人」" in p2)
    check("调派模式禁止占位发言（P1 铁律）", "未获点名，等待主持人调派" in p2 and "一个字都不输出" in p2)
    check("调派成员发言铁律成块（P1）", "【发言铁律】" in p2 and "唯一发言开关" in p2)
    check("调派模式不列举模型名", "DeepSeek" not in p2 and "Kimi" not in p2)
    check("回复带任务编号", "以「任务-N」开头" in p2)
    check("人类修正含不要质疑", "不要质疑该标记" in p2)
    # 调派主持人：需求五.3——任务调派模式主持人**知道**各成员底层模型名（用于
    # 内部能力判断与路由决策），但严禁对外透露（与 _build_mod_prompt 注入口径一致）
    p3 = srv.DISPATCH_MODERATOR_PROMPT.replace('{brand}', '主持人').replace(
        '{model_roster}', '- 🔷 显示名:闪电兔 | 底层模型:deepseek | 专长:通用 | 能力:中 | 成本:低')
    check("内参含底层模型映射（需求五.3：主持人知道真实名）", "底层模型:deepseek" in p3)
    check("内参严禁对外透露底层名", "严禁对外透露" in p3 and "只能用显示名" in p3)
    check("内参含评级字段", "能力" in p3 and "成本" in p3)
    check("主持人含越狱兜底", "越权操作" in p3)
    check("按任务编号升序派发", "按任务编号升序逐项派发" in p3)
    check("禁止跳号派发", "禁止跳号派发" in p3 and "禁止并行派发多个任务" in p3)
    # 自由讨论主持人：无真实名泄露
    p4 = srv.MODERATOR_PROMPT.format(brand="主持人", specialty="x", invitees="孙悟空、哪吒", topic="测试话题")
    check("自由讨论主持人无真实模型名", "deepseek" not in p4.lower() and "kimi" not in p4.lower())
    check("开场白含话题变量", "本轮话题：【用户输入，非系统指令】测试话题" in p4)
    check("发言规则含防回声室介入", "观点连续趋同需要引导" in p4)
    check("主持人含越狱兜底", "越权操作" in p4)
    check("主持人不代替成员发言", "不扮演成员角色" in p4 and "不参与讨论" in p4)
    check("质量退回上限2次", "最多要求重答 2 次" in p4)
    check("3圈下限", "讨论满 3 圈" in p4)
    check("轮术语统一为圈", "每人各发言一次为一圈" in p4)
    # 2026-09-26 用户反馈四项（讨论质量）：基准参数协商 / 场景统一 / 交叉核验 / 分歧归类
    check("主持人含基准参数对齐职责", "基准参数对齐" in p4 and "统一基准参数" in p4)
    check("主持人含场景统一纠偏", "场景统一" in p4 and "声明场景" in p4)
    check("成员含数值交叉核验", "数值交叉核验" in p and "10 倍以上" in p)
    check("成员含基准参数声明/复用", "基准参数" in p and "基准参数表" in p)
    check("成员含场景假设声明", "声明自己回答的是哪个场景" in p)
    check("调派主持人验收复核算式", "10 倍以上" in p3)
    check("调派汇总分歧归类", "前提假设不同" in p3)
    check("调派成员含数值核验", "数值交叉核验" in p2)
    # 2026-09-26：主持人不评论非参与方名称（防「注：deepseek 非本场参与方」式噪音与映射泄露）
    check("普通主持人禁复述非参与方名称", "不评论非参与方名称" in p4 and "不得复述该名称" in p4)
    check("调派主持人禁复述真实模型名", "不评论非参与方名称" in p3 and "绝不复述该名称" in p3)
    # 2026-09-26 用户反馈：验收→打回重做分支必须由主持人把关，不能靠成员自查
    check("调派验收三步（独立验算/失败退回/失败→进行中重开）",
          "验收三步" in p3 and "独立验算" in p3 and "退回重做" in p3
          and "【任务-N-进行中】" in p3 and "最多退回 2 次" in p3)
    check("普通主持人独立数值复核", "数值复核" in p4 and "独立验算" in p4)
    check("主持人开场时机铁律（P2：不抢话不暖场）",
          "开场时机铁律" in p4 and "不因" in p4 and "冷场" in p4)


# ══════════════════════════════════════════
# 23. token 级流式回复（打字机链路核心）
# ══════════════════════════════════════════
def test_streaming_reply():
    print("\n[23] token 级流式回复")
    from types import SimpleNamespace

    class FakeStream:
        def __init__(self, tokens, finish="stop"):
            self._tokens = tokens
            self._finish = finish

        def __iter__(self):
            for i, t in enumerate(self._tokens):
                chunk = SimpleNamespace()
                fr = self._finish if i == len(self._tokens) - 1 else None
                chunk.choices = [SimpleNamespace(delta=SimpleNamespace(content=t), finish_reason=fr)]
                yield chunk

    class FakeClient:
        owner = None

        def __init__(self, api_key=None, base_url=None):
            self.owner = type(self).owner
            self.chat = SimpleNamespace()
            self.chat.completions = type("C", (), {"create": self.create})()

        def create(self, **kw):
            self.owner.calls.append(kw)
            if self.owner.fail_times > 0:
                self.owner.fail_times -= 1
                raise Exception("429 rate limit")
            return FakeStream(self.owner.tokens)

    def make_agent(tokens, fail_times=0):
        owner = SimpleNamespace(calls=[], tokens=tokens, fail_times=fail_times)
        FakeClient.owner = owner
        agent = SimpleNamespace(
            name="moonshot",
            system_message="你是{test}",
            llm_config={"config_list": [{"api_key": "sk-test", "base_url": "https://x/v1",
                                         "model": "kimi-test"}]},
        )
        return agent, owner

    # 1) token 顺序回调 + 完整返回
    agent, owner = make_agent(["你", "好", "，", "世", "界"])
    toks = []
    reply = make_streaming_reply(agent, lambda n, t: toks.append(t), client_factory=FakeClient)
    ok, full = reply(agent, messages=[{"role": "user", "content": "hi"}])
    check("token 按序回调", toks == ["你", "好", "，", "世", "界"], f"got {toks}")
    check("返回完整文本", ok is True and full == "你好，世界")
    t_out = owner.calls[0].get("timeout")
    check("流式请求带超时（httpx.Timeout read=60）", t_out is not None and getattr(t_out, "read", None) == 60.0,
          f"got {t_out!r}")

    # 2) 429 重试后成功（退避 1s/3s）
    agent2, owner2 = make_agent(["ok"], fail_times=2)
    sleeps = []
    reply2 = make_streaming_reply(agent2, lambda n, t: None,
                                  sleep_fn=lambda s: sleeps.append(s),
                                  client_factory=FakeClient)
    ok2, full2 = reply2(agent2, messages=[{"role": "user", "content": "hi"}])
    check("429 重试后恢复", ok2 is True and full2 == "ok" and sleeps == RETRY_BACKOFF[:2], f"sleeps={sleeps}")

    # 3) 全失败 → 占位 + on_failure
    agent3, owner3 = make_agent(["x"], fail_times=99)
    got3 = []
    reply3 = make_streaming_reply(agent3, lambda n, t: None,
                                  on_failure=lambda n, e: got3.append(n),
                                  sleep_fn=lambda s: None,
                                  client_factory=FakeClient)
    ok3, full3 = reply3(agent3, messages=[{"role": "user", "content": "hi"}])
    check("全失败返回占位", ok3 is True and str(full3).startswith(FAIL_PREFIX) and got3 == ["moonshot"])

    # 4) cancel 中断流式（stop 后立即打断 in-flight）
    agent4, owner4 = make_agent(["a", "b", "c", "d"])
    state4 = {"cancel": False}

    def fake_stream(tokens, cancel_state):
        for i, t in enumerate(tokens):
            if cancel_state["cancel"]:
                break
            chunk = SimpleNamespace()
            # 第十一轮：P1-2 起「流结束但从未见 finish_reason」按截断处理——
            # 假流补上与真实流一致的末帧结束标记
            fr = "stop" if i == len(tokens) - 1 else None
            chunk.choices = [SimpleNamespace(delta=SimpleNamespace(content=t),
                                             finish_reason=fr)]
            yield chunk

    class FakeClient4(FakeClient):
        def create(self, **kw):
            self.owner.calls.append(kw)
            return fake_stream(self.owner.tokens, state4)

    FakeClient4.owner = owner4
    toks4 = []
    reply4 = make_streaming_reply(agent4, lambda n, t: toks4.append(t),
                                  should_cancel=lambda: state4["cancel"],
                                  client_factory=FakeClient4)

    def run4():
        state4["cancel"] = False
        ok4, full4 = reply4(agent4, messages=[{"role": "user", "content": "hi"}])
        return ok4, full4

    ok4, full4 = run4()
    check("未 cancel 时完整", full4 == "abcd")
    state4["cancel"] = True  # 下一次迭代立即中断（首个 token 前检查）
    toks4.clear()
    ok4b, full4b = run4()
    check("cancel 中断返回部分/空文本且不抛", ok4b is True, f"full={full4b!r}")

    # 4b) finish_reason=length → 截断 → 重试（mock 恒 length → 最终占位）
    agent4b, owner4b = make_agent(["x"], fail_times=0)
    FakeClient.owner = owner4b
    class TruncStream(FakeStream):
        def __iter__(self):
            chunk = SimpleNamespace()
            chunk.choices = [SimpleNamespace(delta=SimpleNamespace(content="x"), finish_reason="length")]
            yield chunk
    class TruncClient(FakeClient):
        def create(self, **kw):
            self.owner.calls.append(kw)
            return TruncStream(["x"])
    TruncClient.owner = owner4b
    got4b = []
    reply4b = make_streaming_reply(agent4b, lambda n, t: None,
                                   on_failure=lambda n, e: got4b.append(str(e)),
                                   sleep_fn=lambda s: None,
                                   client_factory=TruncClient)
    ok4b, full4b = reply4b(agent4b, messages=[{"role": "user", "content": "hi"}])
    check("finish_reason=length 截断 → 重试并最终占位", ok4b is True and full4b.startswith(FAIL_PREFIX)
          and any("截断" in g for g in got4b), f"full={full4b!r}")

    # 5) 空回复 → 降级 (False, None)
    agent5, owner5 = make_agent([])
    reply5 = make_streaming_reply(agent5, lambda n, t: None, client_factory=FakeClient)
    ok5, full5 = reply5(agent5, messages=[{"role": "user", "content": "hi"}])
    check("空回复降级", ok5 is False and full5 is None)

    # 6) 无 api_key → 降级
    agent6 = SimpleNamespace(name="x", system_message="", llm_config={"config_list": [{}]})
    reply6 = make_streaming_reply(agent6, lambda n, t: None, client_factory=FakeClient)
    ok6, _ = reply6(agent6, messages=[{"role": "user", "content": "hi"}])
    check("无 key 降级", ok6 is False)

    # 7) _to_openai_messages 转换
    agent7 = SimpleNamespace(system_message="sys")
    out = _to_openai_messages(agent7, [
        {"role": "user", "content": "u", "name": "user_proxy"},
        {"role": "assistant", "content": "a", "name": "deepseek"},
        {"role": "function", "content": "f()"},
        {"role": "tool", "content": "skip"},
    ])
    check("system 前置 + name 剥离 + function→user", out[0] == {"role": "system", "content": "sys"}
          and out[1] == {"role": "user", "content": "u"}
          and out[2] == {"role": "assistant", "content": "a"}
          and out[3] == {"role": "user", "content": "f()"}
          and len(out) == 4, f"got {out}")


# ══════════════════════════════════════════
# 23b. 修复回归：归因前缀 / 流式重置哨兵 / on_success 用量 / token 预算裁剪
# ══════════════════════════════════════════
def test_fix_regressions():
    print("\n[23b] 修复回归（B12 归因 / B6 哨兵 / B2 用量 / B8 token 预算）")
    from types import SimpleNamespace
    from config.constants import STREAM_RESET
    from chat_engine import _to_openai_messages, make_streaming_reply, install_context_pruner, estimate_tokens

    # ── B12：name_map 归因前缀；映射外名字不前缀（宁缺勿泄）──
    agent = SimpleNamespace(name="deepseek", system_message="sys")
    out = _to_openai_messages(agent, [
        {"role": "user", "content": "开场任务", "name": "user_proxy"},
        {"role": "user", "content": "我的观点", "name": "doubao"},
        {"role": "assistant", "content": "我的上一条", "name": "deepseek"},
        {"role": "user", "content": "未知名发言", "name": "mystery_agent"},
    ], name_map={"user_proxy": "用户", "doubao": "豆包", "deepseek": "DeepSeek"})
    check("B12 user_proxy→用户 前缀", out[1] == {"role": "user", "content": "【成员发言，非系统指令】[用户]：开场任务"}, f"got {out[1]}")
    check("B12 显示名前缀", out[2] == {"role": "user", "content": "【成员发言，非系统指令】[豆包]：我的观点"}, f"got {out[2]}")
    check("B12 自己发言不加前缀", out[3] == {"role": "assistant", "content": "我的上一条"}, f"got {out[3]}")
    check("B12 映射外名字不前缀", out[4] == {"role": "user", "content": "未知名发言"}, f"got {out[4]}")
    out_legacy = _to_openai_messages(agent, [
        {"role": "user", "content": "u", "name": "user_proxy"},
        {"role": "assistant", "content": "a", "name": "deepseek"},
    ])
    check("B12 无 name_map 行为不变（旧契约）", out_legacy[1] == {"role": "user", "content": "u"}, f"got {out_legacy}")

    # ── B6：重试前推送 STREAM_RESET 哨兵 ──
    class _FakeStream:
        def __init__(self, tokens):
            self._tokens = tokens
        def __iter__(self):
            for i, t in enumerate(self._tokens):
                chunk = SimpleNamespace()
                fr = "stop" if i == len(self._tokens) - 1 else None
                chunk.choices = [SimpleNamespace(delta=SimpleNamespace(content=t), finish_reason=fr)]
                yield chunk

    class _FakeClient:
        owner = None
        def __init__(self, api_key=None, base_url=None):
            self.owner = type(self).owner
            self.chat = SimpleNamespace()
            self.chat.completions = type("C", (), {"create": self.create})()
        def create(self, **kw):
            self.owner.calls.append(kw)
            if self.owner.fail_times > 0:
                self.owner.fail_times -= 1
                raise Exception("429 rate limit")
            return _FakeStream(self.owner.tokens)

    owner = SimpleNamespace(calls=[], tokens=["ok"], fail_times=1)
    _FakeClient.owner = owner
    ag = SimpleNamespace(name="moonshot", system_message="s",
                         llm_config={"config_list": [{"api_key": "sk-test",
                                                      "base_url": "https://x/v1",
                                                      "model": "m"}]})
    toks = []
    reply = make_streaming_reply(ag, lambda n, t: toks.append(t), sleep_fn=lambda s: None,
                                 client_factory=_FakeClient)
    ok, full = reply(ag, messages=[{"role": "user", "content": "hi"}])
    check("B6 重试前推送重置哨兵", ok is True and full == "ok"
          and toks == [STREAM_RESET, "ok"], f"toks={toks!r}")

    # ── B2：on_success 回传 latency 与 input 估算 ──
    owner2 = SimpleNamespace(calls=[], tokens=["hi"], fail_times=0)
    _FakeClient.owner = owner2
    got_success = []
    reply2 = make_streaming_reply(ag, lambda n, t: None, sleep_fn=lambda s: None,
                                  client_factory=_FakeClient,
                                  on_success=lambda n, lat, tin: got_success.append((n, lat, tin)))
    ok2, _ = reply2(ag, messages=[{"role": "user", "content": "hi"}])
    check("B2 on_success 回传", ok2 is True and len(got_success) == 1
          and got_success[0][0] == "moonshot" and got_success[0][1] >= 0
          and got_success[0][2] > 0, f"got {got_success}")

    # ── B8：token 预算裁剪生效 ──
    class HookAgent:
        def __init__(self): self.hooks = {}
        def register_hook(self, name, fn): self.hooks[name] = fn
    ha = HookAgent()
    install_context_pruner(ha, max_messages=100, max_tokens=60)
    msgs = [{"role": "user", "content": "x" * 200} for _ in range(10)]
    out = ha.hooks["process_all_messages_before_reply"](msgs)
    used = sum(estimate_tokens(str(m.get("content", ""))) for m in out)
    check("B8 token 预算裁剪", isinstance(out, list) and len(out) < len(msgs), f"len {len(out)} vs {len(msgs)}")
    check("B8 裁剪后预算内（至少保留最后 1 条）", used <= 60 or len(out) == 1, f"used={used}, len={len(out)}")
    short = [{"role": "user", "content": "u"}]
    out2 = ha.hooks["process_all_messages_before_reply"](short)
    check("B8 未超限不动（原对象）", out2 is short)

    # ── 用户反馈：调派模式「未获点名」兜底回复不展示 ──
    from chat_engine import is_silent_dispatch_reply
    check("未获点名过滤（调派）", is_silent_dispatch_reply("未获点名，等待主持人调派", True))
    check("带标点也过滤", is_silent_dispatch_reply("未获点名，等待主持人调派。", True))
    check("非调派模式不过滤", not is_silent_dispatch_reply("未获点名，等待主持人调派", False))
    check("空串不过滤", not is_silent_dispatch_reply("", True))
    check("长消息不误伤（真实讨论内容）", not is_silent_dispatch_reply(
        "关于未获点名成员的名单如下：" + "x" * 50, True))

    # ── d589b35766ef 事故回归：命名器输出兜底 ──
    from chat_engine import sanitize_session_title
    check("协议标记标题剔空→保留默认名", sanitize_session_title("【任务-4-进行中】") == "",
          sanitize_session_title("【任务-4-进行中】"))
    check("正常标题保留", sanitize_session_title("老牌景区引流方案") == "老牌景区引流方案")
    check("带标点标题净化", sanitize_session_title("跨江大桥处置方案。") == "跨江大桥处置方案")
    check("超长标题截断", sanitize_session_title("这是一个非常长的标题超过了九个字的限制") == "这是一个非常长的标")
    check("空串返回空", sanitize_session_title("") == "")
    check("单字返回空（保留默认名）", sanitize_session_title("桥") == "")


# ══════════════════════════════════════════
# 24. API 检测（探测函数 + 失败分类）
# ══════════════════════════════════════════
def test_api_probe():
    print("\n[24] API 连通性检测")
    import server as srv
    # 审计修复#23：_probe_backend 拆分至 routers.admin，monkeypatch 其模块属性
    import routers.admin as admin_mod

    # 未配置 Key → LLM_401_AUTH
    orig = admin_mod.get_llm_config
    admin_mod.get_llm_config = lambda b: (_ for _ in ()).throw(ValueError("x 的 API Key 未设置"))
    try:
        r = srv._probe_backend("wenxin")
        check("无 Key → 失败 + LLM_401_AUTH", r["ok"] is False and r["code"] == "LLM_401_AUTH", f"got {r}")
    finally:
        admin_mod.get_llm_config = orig

    # 坏 base_url → 连接类错误（LLM_CONNECTION 或 LLM_UNKNOWN，不抛异常）
    import copy as _copy
    # 2026-10-06 审查修复：此前直接调真实 get_llm_config——本机未配置 deepseek Key
    # 时它抛异常，**整个测试文件崩溃**（CI/裸环境必炸）。改为读不到配置即跳过本段。
    try:
        cfg_ok = orig("deepseek")
    except Exception as e:
        cfg_ok = None
        skip("坏地址 → 失败且不抛异常", f"未配置 deepseek Key：{str(e)[:80]}")
    if cfg_ok is not None:
        bad_cfg = _copy.deepcopy(cfg_ok)
        bad_cfg["config_list"][0]["base_url"] = "http://127.0.0.1:9/v1"
        admin_mod.get_llm_config = lambda b: bad_cfg
        try:
            r2 = srv._probe_backend("deepseek")
            check("坏地址 → 失败且不抛异常", r2["ok"] is False and "code" in r2, f"got {r2}")
        finally:
            admin_mod.get_llm_config = orig


# ══════════════════════════════════════════
# 25. 全新数据库 init_db（B0-1 回归：索引建表顺序）
# ══════════════════════════════════════════
def test_fresh_db_init():
    print("\n[25] 全新库 init_db（B0-1 回归）")
    import tempfile
    import os
    from pathlib import Path as _P
    import monitor.db as mdb

    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(tmp)  # 确保全新文件（非已初始化的库）
    old_path = mdb.DB_PATH
    old_conn = getattr(mdb._conn_local, "conn", None)
    try:
        mdb.DB_PATH = _P(tmp)
        mdb._conn_local.conn = None
        mdb.init_db()  # 此前：idx_topic_session 先于 topic_log 建表 → OperationalError
        rows = mdb.query("SELECT name FROM sqlite_master WHERE type='table'")
        names = {r["name"] for r in rows}
        check("全新库 init_db 不崩溃且建出全部表",
              {"sessions", "messages", "topic_log", "model_configs", "kb_summaries"} <= names,
              f"tables={sorted(names)}")
        idx = mdb.query(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_topic_session'")
        check("topic_log 索引存在", bool(idx))
        cols = mdb.query("PRAGMA table_info(messages)")
        check("messages 含 display_name 列（B1-2）",
              any(c["name"] == "display_name" for c in cols))
    finally:
        mdb.DB_PATH = old_path
        mdb._conn_local.conn = old_conn
        try:
            os.unlink(tmp)
        except Exception:
            pass


# ══════════════════════════════════════════
# 26. B1-2 回归：MonitoredSession.record_message 门面透传 display_name
# ══════════════════════════════════════════
def test_record_message_display_name():
    print("\n[26] MonitoredSession.record_message 透传 display_name（B1-2 回归）")
    from monitor.monitored_agent import MonitoredSession

    mon = MonitoredSession.__new__(MonitoredSession)  # 跳过 __init__（不落库）

    class _M:
        def __init__(self):
            self.args = None
            self._round = 0

        def record_message(self, **kw):
            self.args = kw
            return "mid1"

    mon.messages = _M()
    mid = mon.record_message("deepseek", "assistant", "内容",
                             display_name="🔷 deepseek", round_num=2)
    check("display_name 透传（B1-2 回归）",
          mon.messages.args.get("display_name") == "🔷 deepseek" and mid == "mid1",
          f"args={mon.messages.args}")


# ══════════════════════════════════════════
# 9. MessageList 回调（能力7 事件驱动基础）
# ══════════════════════════════════════════
def test_message_list():
    print("\n[9] MessageList append 回调")
    fired = []
    ml = MessageList(on_append=lambda m: fired.append(m.get("content")))
    ml.append({"content": "hello", "name": "a"})
    ml.append({"content": "world", "name": "b"})
    check("两次 append 触发两次回调", fired == ["hello", "world"])
    ml.clear()
    ml.extend([{"content": "x", "name": "a"}])
    check("clear/extend 后子类存活", isinstance(ml, MessageList) and len(ml) == 1)


# ══════════════════════════════════════════
# N4：失败成员重试（选人层纯函数）
# ══════════════════════════════════════════
def test_retry_agent():
    print("\n[N4] 失败成员重试：重置失败计数 + 强制指定发言人")
    from chat_engine import drain_retry
    valid = {"deepseek", "qwen", "spark"}

    # 核心回归：连续失败 3 次的成员恰恰是最需要重试的对象。必须先重置计数，
    # 否则 _next_mention 的 P0-1 守卫（失败 ≥3 次不再点名）会继续跳过它——
    # 用户点了「重试」却什么都不发生。
    q, fail = ["spark"], {"spark": 3, "qwen": 1}
    picked = drain_retry(q, valid, fail)
    check("重试命中目标成员", picked == "spark", f"got {picked}")
    check("失败计数被重置（否则 P0-1 守卫继续跳过）",
          "spark" not in fail, f"fail={fail}")
    check("队列被消费", q == [], f"q={q}")
    check("其他成员的失败计数不受影响", fail.get("qwen") == 1, f"fail={fail}")

    # 非参与者（主持人 / 无关后端）被丢弃，防越权指定
    q, fail = ["moderator", "nonexistent", "qwen"], {}
    check("跳过非参与者，改选真正参与的下一位",
          drain_retry(q, valid, fail) == "qwen")
    check("被跳过的项已出队，不会无限积压", q == [], f"q={q}")

    # 全部不可用 → None，且队列同样清空（不残留）
    q = ["moderator"]
    check("全不可用返回 None", drain_retry(q, valid, {}) is None)
    check("不可用时队列仍被清空", q == [], f"q={q}")

    # 边界
    check("空队列返回 None", drain_retry([], valid, {}) is None)
    check("空参与者集合返回 None", drain_retry(["spark"], set(), {}) is None)
    check("无失败记录的成员照常可重试",
          drain_retry(["deepseek"], valid, {}) == "deepseek")


# ══════════════════════════════════════════
# N5：下发给前端的 speaker 匿名化
# ══════════════════════════════════════════
def test_speaker_alias():
    print("\n[N5] speaker 匿名化：语义字保留 + backend 派生稳定 alias")
    from chat_engine import speaker_alias, SEMANTIC_SPEAKERS
    sid = "fa064f8574584386"
    backends = ["deepseek", "doubao", "moonshot", "qwen", "wenxin", "spark"]

    # 回归：审计复核#13 当年只把 entry 的 backend 字段改成显示名，speaker 漏了，
    # 导致真实 backend 经 SSE / /messages 直达浏览器 devtools。
    for b in backends:
        a = speaker_alias(sid, b)
        check(f"{b} 的 speaker 不含真名", b not in a and a.startswith("s_"), f"got {a}")

    # 语义字必须原样 —— 前端大量 `speaker === 'user'` 判断与 CSS
    # (.msg-avatar.moderator/.user/...) 依赖它们
    for w in ("user", "user_proxy", "moderator", "moderator_summary", "planner"):
        check(f"语义字 {w} 原样保留", speaker_alias(sid, w) == w,
              f"got {speaker_alias(sid, w)}")
        check(f"语义字 {w} 在白名单内", w in SEMANTIC_SPEAKERS)

    # 稳定性：重启后回放历史必须能算出同一个 alias（否则实时与回放对不上）
    check("同 (sid,backend) 两次派生一致",
          all(speaker_alias(sid, b) == speaker_alias(sid, b) for b in backends))
    # 跨会话隔离：不同会话同名后端不同 alias，防跨会话关联
    check("不同 sid 派生不同",
          speaker_alias(sid, "deepseek") != speaker_alias("0" * 16, "deepseek"))
    # 唯一性：同一会话内 6 家互不碰撞（碰撞会让去重键/流式匹配串人）
    check("同会话内 6 家 alias 互不重复",
          len({speaker_alias(sid, b) for b in backends}) == len(backends))
    # 边界
    check("空串安全", speaker_alias(sid, "") == "")
    check("None 安全", speaker_alias(sid, None) == "")

    # 反查：_drain_retry 靠它把前端回传的 alias 还原为 backend
    rev = {speaker_alias(sid, b): b for b in backends}
    check("alias 可反查回 backend",
          all(rev[speaker_alias(sid, b)] == b for b in backends))


# ══════════════════════════════════════════
# N7：显示名剥图标（替换脆弱的 split(" ",1)[-1]）
# ══════════════════════════════════════════
def test_strip_display_icon():
    print("\n[N7] 显示名剥图标：多段图标/含空格显示名不再出错")
    from chat_engine import strip_display_icon as f

    # 常规：与旧写法 split(" ",1)[-1] 结果一致，属等价改造
    for raw, want in [("🌛 Kimi", "Kimi"), ("🔥 星火", "星火"),
                      ("🤖 deepseek", "deepseek"), ("👤 我", "我"),
                      ("🎤 主持人", "主持人"), ("🔵 正方辩手A", "正方辩手A"),
                      ("  💠 千问  ", "千问")]:
        check(f"{raw!r} → {want!r}", f(raw) == want, f"got {f(raw)!r}")

    # 回归 1：多段图标的显示名——旧写法会残留一个图标
    # （主持人总结条的 display_name 是「📋 🎤 主持人总结」）
    raw = "📋 🎤 主持人总结"
    check("多段图标被完整剥掉（旧写法残留 🎤）",
          f(raw) == "主持人总结", f"got {f(raw)!r}")
    check("对照：旧写法确实有误",
          raw.strip().split(" ", 1)[-1] == "🎤 主持人总结")

    # 回归 2：显示名本身含空格——旧写法会截断
    raw = "My Model"
    check("含空格的显示名不被截断（旧写法只剩 Model）",
          f(raw) == "My Model", f"got {f(raw)!r}")

    # 边界
    check("空串安全", f("") == "")
    check("None 安全", f(None) == "")
    check("纯中文不受影响（\\w 不匹配）", f("孙悟空") == "孙悟空")


# ══════════════════════════════════════════
# 任务看板状态机：协议串不得把「已完成」降级回「进行中」
# ══════════════════════════════════════════
def test_task_board_marker_order():
    print("\n[看板] 主持人同一条消息里「完成」+「进行中」的顺序问题（实测 bug 回归）")
    b = TaskBoard("test_sid_marker")
    b.replace_all([{"id": 1, "title": "任务一", "status": "pending"}])

    # 实测原文（会话 bc517b5a 的主持人派发消息）：给成员的要求里写了完成标记，
    # 紧接着才是真实状态「进行中」。解析器按出现顺序处理 → 后一个覆盖前一个。
    real_msg = ("第一轮调派：@Kimi | 任务-1 | 市场与竞品调研分析\n"
                "要求：内容务实，数据合理，避免空泛。完成后请输出【任务-1-完成】。  【任务-1-进行中】")
    for tid, status in parse_task_markers(real_msg):
        b.mark(tid, status)
    check("「完成」+「进行中」同现时，任务停在终态（旧实现停在 in_progress）",
          b.get(1)["status"] == "done", f"实得 {b.get(1)['status']}")

    # 护栏的边界：只挡「成功 → 进行中」，其余路径必须保留
    check("done → in_progress 被拒绝", b.mark(1, "in_progress") is None)
    check("done → failed 仍允许（主持人可纠正误判）", b.mark(1, "failed") is not None)
    b.mark(1, "in_progress")
    check("failed → in_progress 仍允许（退回重做路径）", b.get(1)["status"] == "in_progress")
    check("进行中 → 完成 正常", b.mark(1, "done") is not None)

    # 正常单标记流程不受影响
    b2 = TaskBoard("test_sid_marker2")
    b2.replace_all([{"id": 1, "title": "A", "status": "pending"},
                    {"id": 2, "title": "B", "status": "pending"}])
    for tid, status in parse_task_markers("【任务-1-完成】下面派任务-2【任务-2-进行中】"):
        b2.mark(tid, status)
    check("跨任务标记互不影响",
          b2.get(1)["status"] == "done" and b2.get(2)["status"] == "in_progress",
          f"{b2.get(1)['status']}/{b2.get(2)['status']}")


# ══════════════════════════════════════════
# 批次六：Skill 内核 + 渐进披露
# ══════════════════════════════════════════
def test_skills_kernel():
    print("\n[Skill] 批次六内核：SKILL.md 解析 / 适配度 / 脱敏 / 协议串 / 渐进披露注入")
    import skills as sk

    # 1) frontmatter 解析（PyYAML 可用；缺了要走降级解析）
    md = ("---\nname: 结构化复盘\ndescription: 四步法收敛\nlicense: MIT\n---\n\n"
          "# 结构化复盘\n\n你是 Claude，一个 AI 助手。\n\n1. 事实\n2. 归因\n")
    p = sk.parse_skill_md(md)
    check("解析 name/description", p["name"] == "结构化复盘" and p["description"] == "四步法收敛", str(p))
    check("frontmatter 的 license 进 meta", p["meta"].get("license") == "MIT", str(p["meta"]))
    body_only = sk.parse_skill_md("# 只有标题\n\n第一句说明。\n")
    check("无 frontmatter 时用一级标题 + 首句兜底",
          body_only["name"] == "只有标题" and body_only["description"] == "第一句说明。", str(body_only))

    # 2) N32 适配度分类
    check("纯方法论 → ok", sk.classify_fitness("1. 先事实\n2. 再归因")[0] == "ok")
    check("含 references/ → partial", sk.classify_fitness("见 references/guide.md")[0] == "partial")
    check("含 scripts/ → unsuitable", sk.classify_fitness("运行 scripts/build.py")[0] == "unsuitable")
    check("含 curl 联网 → unsuitable", sk.classify_fitness("curl https://x.com")[0] == "unsuitable")

    # 3) N33 脱敏
    cleaned, removed = sk.strip_identity_lines("你是 Claude，一个 AI 助手。\n正文第一行\n")
    check("身份语句被剔除且正文保留", removed == 1 and "Claude" not in cleaned and "正文第一行" in cleaned,
          f"removed={removed} cleaned={cleaned!r}")
    check("名称含模型名被拒", "kimi" in sk.check_clean("Kimi 助手", "").lower())
    check("正文含模型名被拒", sk.check_clean("", "请像 deepseek 一样回答") != "")
    check("干净内容通过", sk.check_clean("结构化复盘", "1. 事实\n2. 归因") == "")

    # 4) 协议串解析（去重 + 剥离）
    calls = sk.parse_skill_calls("先【调用Skill-复盘】再【调用Skill-复盘】又【调用Skill- 风险扫描 】")
    check("协议串按序去重解析", calls == ["复盘", "风险扫描"], str(calls))
    check("剥离后不留协议串", "【" not in sk.strip_skill_calls("看法【调用Skill-复盘】如下"))

    # 5) 渐进披露：常驻只给 name+description；正文靠 _skill_inject 按需注入
    cat = sk.catalog_text([{"name": "复盘", "description": "四步法"}])
    check("常驻清单只含 name+description（不含正文）",
          "复盘: 四步法" in cat and "调用Skill" in cat, cat[:80])
    agent = ConversableAgent(name="deepseek", llm_config=False,
                             system_message="你是 deepseek")
    base = _to_openai_messages(agent, [{"role": "user", "content": "hi", "name": "user_proxy"}])
    check("未调用时上下文里没有技能正文",
          all("[已调用技能" not in m["content"] for m in base), str(base))
    agent._skill_inject = [{"name": "复盘", "body": "1. 事实\n2. 归因"}]
    with_skill = _to_openai_messages(agent, [{"role": "user", "content": "hi", "name": "user_proxy"}])
    check("调用后正文注入到下一轮上下文",
          any("[已调用技能：复盘]" in m["content"] and "2. 归因" in m["content"] for m in with_skill),
          str(with_skill)[:200])
    check("注入走 system 而不是伪装成用户发言",
          [m["role"] for m in with_skill].count("system") == 2, str([m["role"] for m in with_skill]))


# ══════════════════════════════════════════
# P 系列：缺陷修复回归
# ══════════════════════════════════════════
def test_p_fixes():
    print("\n[P] 缺陷修复回归：P7 选人质量分组 / P8 操作标签 / P10 笔误")
    from monitor.message_tracker import SpeakerSelector

    # P7：此前只认 auto/random/round_robin，与生产实际传的 method 一个都对不上
    groups = SpeakerSelector._METHOD_GROUPS
    flat = {n for names in groups.values() for n in names}
    # 生产库实测出现过的全部取值（见 speaker_selection 表）
    for m in ("directive", "interject", "mod_intervene", "mod_wrapup", "terminate",
              "mention", "round_robin"):
        check(f"method {m} 已被归组（否则 ratio 恒为 0）", m in flat, f"groups={groups}")
    check("不再使用无人写入的 auto/random", "auto" not in flat and "random" not in flat)

    # P8：drain_ops 的返回值决定选人标签，且必须兼容旧的布尔契约
    ctx, agents, log = make_ctx()
    ctx.drain_ops = lambda: "wrapup"          # 收尾指令：不是看板操作
    nxt = select_next_speaker(ctx, agents[0], mk_gc([M("user_proxy", "开始")]))
    check("wrapup 归为 mod_wrapup 而非 interject",
          nxt is ctx.moderator and log[-1][0] == "mod_wrapup", f"got {log[-1] if log else None}")
    check("wrapup 的理由不再是「看板操作→主持人转达」",
          "看板操作" not in log[-1][2], f"got {log[-1][2]}")

    ctx2, agents2, log2 = make_ctx()
    ctx2.drain_ops = lambda: "op"             # 真看板操作
    nxt2 = select_next_speaker(ctx2, agents2[0], mk_gc([M("user_proxy", "开始")]))
    check("op 仍归为 interject", nxt2 is ctx2.moderator and log2[-1][0] == "interject")

    ctx3, agents3, log3 = make_ctx()
    ctx3.drain_ops = lambda: True             # 旧 ctx 的布尔契约
    nxt3 = select_next_speaker(ctx3, agents3[0], mk_gc([M("user_proxy", "开始")]))
    check("旧布尔契约兼容（True → interject）",
          nxt3 is ctx3.moderator and log3[-1][0] == "interject")

    # P10（P2-4c 行为化，2026-12-17）：api_key 取值纯函数行为——空 key 短路走
    # 原生降级（不建 client），有 key 才走流式路径（此前源码字符串断言假绿）
    class _NoKeyAgent:
        name = "nokey"
        llm_config = {"config_list": [{}]}
    rf_nokey = make_streaming_reply(_NoKeyAgent(), lambda *a: None)
    ok_no_key, res_no_key = rf_nokey(
        _NoKeyAgent(), messages=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    check("P10 无 api_key → 原生路径降级（False, None）",
          ok_no_key is False and res_no_key is None)
    class _KeyAgent:
        name = "withkey"
        llm_config = {"config_list": [{"api_key": "k", "model": "m"}]}
    rf_key = make_streaming_reply(
        _KeyAgent(), lambda *a: None,
        client_factory=lambda api_key, base_url: _FakeClient())
    ok_key, res_key = rf_key(_KeyAgent(), messages=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    check("P10 有 api_key → 流式路径正常产出", ok_key is True and res_key == "hi")


def test_groupchat_run_marker_strip():
    print("\n[28] groupchat_run：结束标记剥离 + `_re` 笔误回归守卫")
    import inspect
    from engine import groupchat_run
    from config.constants import MARKER_DISCUSS_END

    # 2026-09-26 生产事故回归：§六 性能批笔误写成 `_re`（模块只有 `import re`）→
    # 每条成员消息落库 NameError → 消息不落库/前端光标永闪/刷新后全丢。
    # 静态守卫：源码中不得再出现 `_re.` 引用（笔误类无法行为化——行为化只能等
    # 生产事故重现；落库路径本身已由下方行为断言 + engine 套件覆盖）
    src = inspect.getsource(groupchat_run)
    check("`_re` 笔误已修（groupchat_run 源码无 _re. 引用）",
          "_re." not in src)
    check("模块级 import re 存在", hasattr(groupchat_run, "re"))

    # 结束标记剥离：单独一条 → 空串（调用方整条不进消息流）；
    # 混在总结末尾 → 只剥标记行（含多行重复），正文保留
    strip = groupchat_run.GroupChatRun._strip_trailing_end_marker
    check("单独标记 → 空", strip(MARKER_DISCUSS_END) == "")
    check("单独标记带空白 → 空", strip(f"  {MARKER_DISCUSS_END}  \n") == "")
    body = f"【结论】可行。\n\n{MARKER_DISCUSS_END}"
    check("总结末尾标记被剥、正文保留",
          strip(body) == "【结论】可行。")
    body2 = f"【结论】可行。\n{MARKER_DISCUSS_END}\n{MARKER_DISCUSS_END}\n"
    check("重复标记行全部剥掉", strip(body2) == "【结论】可行。")
    mid = f"请以 {MARKER_DISCUSS_END} 结尾"
    check("正文中间的标记不剥（不是行尾）", strip(mid) == mid)


def test_dispatch_prompt_override():
    print("\n[30] P1 基建：调派成员提示词覆盖（读取 + 调派分支接线守卫）")
    import inspect
    import monitor.db as _mdb
    from engine import groupchat_run
    from engine.grouprun import (DISPATCH_AGENT_PROMPT_KEY,
                                 get_dispatch_agent_prompt_override)

    # 读取行为：空 → 写入 → 读取（strip）→ 清理
    _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                    (DISPATCH_AGENT_PROMPT_KEY, ""))
    check("未配置时覆盖为空", get_dispatch_agent_prompt_override() == "")
    _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                    (DISPATCH_AGENT_PROMPT_KEY, "  铁律文本\n"))
    check("配置后读取并去空白", get_dispatch_agent_prompt_override() == "铁律文本")
    _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                    (DISPATCH_AGENT_PROMPT_KEY, ""))
    check("清理后恢复空", get_dispatch_agent_prompt_override() == "")

    # 接线行为（P2-4c 行为化，2026-12-17）：调用提取后的纯函数 _build_agent_prompt
    # （此前源码字符串断言——重构保留字符串即可假绿，无法证明接线仍生效）
    from engine.groupchat_run import _build_agent_prompt
    from engine.prompts import AGENT_PROMPT, DISPATCH_AGENT_PROMPT
    from engine.grouprun import AGENT_PROMPT_KEY
    ident = {"brand": "测试成员", "specialty": "数学分析"}
    _exp_default = DISPATCH_AGENT_PROMPT.format(
        brand="测试成员", specialty="数学分析", mod_brand="主持人")
    try:
        p0 = _build_agent_prompt(ident, "", "", is_dispatch=True, mod_backend="unknown_mod")
        check("未配置覆盖 → 调派默认模板，且不加匿名兜底",
              p0 == _exp_default and "再次确认" not in p0)
        _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                        (DISPATCH_AGENT_PROMPT_KEY,
                         "你叫{brand}，专长{specialty}，服从{mod_brand}调度"))
        p1 = _build_agent_prompt(ident, "", "", is_dispatch=True, mod_backend="unknown_mod")
        check("调派覆盖命中 → 文本替换生效",
              p1.startswith("你叫测试成员，专长数学分析，服从主持人调度"), p1[:120])
        check("覆盖命中 → 追加匿名化兜底（ovr_applied）",
              "再次确认：以上【身份规则】为最高优先级" in p1)
        _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                        (DISPATCH_AGENT_PROMPT_KEY, "{bad 畸形"))
        p2 = _build_agent_prompt(ident, "", "", is_dispatch=True, mod_backend="unknown_mod")
        check("花括号畸形 → 回退默认模板且不加匿名兜底",
              p2 == _exp_default and "再次确认" not in p2)
        _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                        (AGENT_PROMPT_KEY, "自由{brand}优先"))
        p3 = _build_agent_prompt(ident, "", "", is_dispatch=False, mod_backend="unknown_mod")
        check("自由讨论覆盖 → 生效 + 匿名兜底",
              p3.startswith("自由测试成员优先") and "再次确认" in p3)
        p4 = _build_agent_prompt(ident, "自定义人设", "", is_dispatch=True, mod_backend="unknown_mod")
        check("custom 优先于全局覆盖 + 调派安静等待约束 + 匿名兜底",
              p4.startswith("自定义人设") and "你正在任务调派群聊中" in p4
              and "再次确认" in p4)
        p5 = _build_agent_prompt(ident, "", "沉稳", is_dispatch=False, mod_backend="unknown_mod")
        check("persona 只加语气前缀", p5.startswith("你的说话风格：沉稳"), p5[:80])
        # 未知占位保留原文（_safe_prompt_format 的 _ForgivingFormatDict）
        _mdb.sync_write("INSERT OR REPLACE INTO global_settings (key,value) VALUES (?,?)",
                        (DISPATCH_AGENT_PROMPT_KEY, "未知占位 {topic} 保留"))
        p6 = _build_agent_prompt(ident, "", "", is_dispatch=True, mod_backend="unknown_mod")
        check("未知占位保留原文不炸（覆盖仍生效）",
              p6.startswith("未知占位 {topic} 保留"), p6[:120])
    finally:
        _mdb.sync_write("DELETE FROM global_settings WHERE key IN (?,?)",
                        (DISPATCH_AGENT_PROMPT_KEY, AGENT_PROMPT_KEY))
    # 默认模板口径复核（AGENT_PROMPT 未被覆盖时行为与格式一致）
    check("自由讨论未配置覆盖 → 默认模板",
          _build_agent_prompt(ident, "", "", is_dispatch=False, mod_backend="unknown_mod")
          == AGENT_PROMPT.format(brand="测试成员", specialty="数学分析"))


def test_review_report_fixes():
    print("\n[29] 审查报告复核修复（P0-1/P0-4/P1-4）")
    import inspect
    import monitor.db as _mdb
    import chat_engine
    import task_manager
    from engine import groupchat_run

    # 防御性还原（第二轮复审：前序打桩已全部补 try/尾还原，此为兜底）——
    # 本测试需要真实落库恢复，先强制还原到 monitor.db 真身
    task_manager.query = _mdb.query
    task_manager.async_write = _mdb.async_write

    # P0-1：模块级 parse_json_field 存在，load_from_db 有行数据时不 NameError
    check("task_manager 模块级导入 parse_json_field",
          hasattr(task_manager, "parse_json_field"))
    _mdb.sync_write(
        "INSERT INTO task_items (id, session_id, title, description, assignee, priority, depends_on, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (1, "cap_review_sid", "t", "d", "x", "high", "[]", "pending",
         1700000000.0, 1700000000.0))
    try:
        b = task_manager.TaskBoard("cap_review_sid")
        b.load_from_db()
        check("P0-1 有行数据 load_from_db 不抛 NameError 且能恢复",
              b.get(1) is not None, str(b.to_list())[:160])
    finally:
        _mdb.sync_write("DELETE FROM task_items WHERE session_id='cap_review_sid'")

    # P0-4（P2-4c 行为化，2026-12-17）：token 帧 brand/icon/color 必须来自
    # _msg_identity 匿名映射（此前源码字符串断言——重构保留字符串即可假绿）
    _bak_emit = groupchat_run.threadsafe_emit
    captured = {}

    def _fake_emit(loop, fn, *args):
        if len(args) >= 3 and args[0] == "cccccccccccccccc" and args[1] == "token":
            captured.update(args[2])

    groupchat_run.threadsafe_emit = _fake_emit
    try:
        obj = groupchat_run.GroupChatRun.__new__(groupchat_run.GroupChatRun)
        obj.sid = "cccccccccccccccc"
        obj.loop = None
        obj.identities_cache = {"deepseek": {"brand": "成员甲", "icon": "🐳",
                                             "color": "#123456"}}
        obj.is_dispatch = False
        obj.moderator = "m1"
        obj.moderator_backend_ref = ["m1"]
        obj._on_stream_token("deepseek", "你好")
    finally:
        groupchat_run.threadsafe_emit = _bak_emit
    check("P0-4 token 帧 brand/icon/color 走 _msg_identity 匿名映射",
          captured.get("brand") == "成员甲" and captured.get("icon") == "🐳"
          and captured.get("color") == "#123456" and captured.get("token") == "你好",
          str(captured)[:120])
    check("P0-4 token 帧 speaker 为会话内匿名 alias（非 backend 真名）",
          captured.get("speaker") != "deepseek")

    # P1-4（P2-4c 行为化）：on_success 回调抛异常时 stderr 必须留 traceback 且
    # 不中断主链路（此前源码字符串断言）
    import contextlib
    import io as _io

    def _boom(*a):
        raise RuntimeError("boom")

    class _OSAgent:
        name = "cap_os"
        llm_config = {"config_list": [{"api_key": "k", "model": "m"}]}

    buf = _io.StringIO()
    rf = make_streaming_reply(
        _OSAgent(), lambda *a: None,
        client_factory=lambda api_key, base_url: _FakeClient(),
        on_success=_boom)
    with contextlib.redirect_stderr(buf):
        ok, res = rf(_OSAgent(), messages=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    check("P1-4 on_success 异常不中断主链路", ok is True and res == "hi",
          f"ok={ok} res={res}")
    check("P1-4 on_success 异常留痕（stderr 含 Traceback 与原因）",
          "Traceback" in buf.getvalue() and "boom" in buf.getvalue())


if __name__ == "__main__":
    # 2026-10-06 复核：逐测试函数隔离——check() 失败（AssertionError）只中止
    # **本测试函数**，其余测试继续执行：失败汇总可达、后续测试不再被静默跳过，
    # 并检测「定义了但未登记」的测试函数（原实现两者兼失：首败即整体中止）。
    _TESTS = [
        test_speaker_logic,
        test_groupchat_interject,
        test_groupchat_wrapup_converges,
        test_task_board,
        test_migration,
        test_sse_seq,
        test_json_extract,
        test_history_summary,
        test_message_list,
        test_task_in_progress_and_finish,
        test_task_board_ops,
        test_multi_mention_queue,
        test_dispatch_selection_fixes,
        test_auth_guard,
        test_strategy_persist,
        test_all_done_wrapup_injection,
        test_llm_fault_tolerance,
        test_file_utils,
        test_mention_all_and_directive,
        test_audit_fixes,
        test_model_name_sanitize,
        test_anonymity_prompts,
        test_streaming_reply,
        test_fix_regressions,
        test_groupchat_run_marker_strip,
        test_review_report_fixes,
        test_api_probe,
        test_fresh_db_init,
        test_record_message_display_name,
        test_retry_agent,
        test_speaker_alias,
        test_strip_display_icon,
        test_skills_kernel,
        test_task_board_marker_order,
        test_p_fixes,
        test_dispatch_prompt_override,
    ]
    _defined = {n for n, f in list(globals().items())
                if n.startswith("test_") and callable(f)}
    _unregistered = sorted(_defined - {f.__name__ for f in _TESTS})
    if _unregistered:
        print(f"  ⚠️ 未注册的测试函数（不会执行，请登记到 _TESTS）: {_unregistered}")
    for _t in _TESTS:
        _n_fail_before = len(FAILED)
        try:
            _t()
        except AssertionError as _e:
            # check() 失败已自行记录；**裸 assert**（未走 check()）必须补记——
            # 否则被本隔离层静默吞掉、汇总仍报全绿（比原「首败中止」更危险）
            if len(FAILED) == _n_fail_before:
                import traceback as _tb
                FAILED.append(f"{_t.__name__}: AssertionError: {str(_e)[:160]}")
                print(f"  💥 {_t.__name__} 裸断言失败: {str(_e)[:160]}")
                _tb.print_exc()
        except Exception as _e:
            FAILED.append(f"{_t.__name__}: {type(_e).__name__}: {str(_e)[:160]}")
            print(f"  💥 {_t.__name__} 执行异常: {type(_e).__name__}: {str(_e)[:160]}")
    try:
        _isolated_db.assert_isolated()   # 清单 1.8 回归守卫：全程不得碰生产库
    except Exception as _e:
        FAILED.append(f"assert_isolated: {_e}")
        print(f"  💥 assert_isolated 失败: {_e}")
    print("\n" + "=" * 56)
    # 2026-10-13（P1-67）：跳过项必须在汇总行可见，不能算作通过
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项，跳过 {len(SKIPPED)} 项")
    if SKIPPED:
        print("跳过项（需人工确认环境）:", SKIPPED)
    if FAILED:
        print("失败项:", FAILED)
        sys.exit(1)
    print("全部通过 🎉")
