"""
全局状态容器（审计修复#23：server.py 拆分第一步）

全部可变会话状态与 SSE 基础设施集中于此，server / engine / routers 共享引用。
server.py 保持 re-export 以兼容既有测试与调用方。
"""
import queue
import threading
import time
import logging
import os
from collections import defaultdict, deque
from pathlib import Path

from config.constants import SSE_BUFFER_MAX


class LockedDefaultDict(defaultdict):
    """带锁 get-or-create 的 defaultdict（清单 2.5）。

    普通 defaultdict 的 __missing__ 不加锁：两个线程首次访问同一 sid 时工厂会
    执行两次，后建容器覆盖先建——生产者 put 进队列 A、消费者 get 到队列 B，
    插话/看板操作/强制指令**静默丢失**。此类对「创建并插入默认值」整步加锁
    （double-check），保证同一 sid 只有一个容器实例。

    P1-3 修复：新增 _write_lock 保护后续写操作（__setitem__ 等），
    防止并发修改同一容器时丢失更新。计数器的读改写（+=）仍须走
    _locked_incr 或显式持 state_lock，或使用 write_lock() 上下文管理器。
    """

    def __init__(self, default_factory=None):
        super().__init__(default_factory)
        self._create_lock = threading.Lock()
        self._write_lock = threading.RLock()

    def __missing__(self, key):
        with self._create_lock:
            # double-check：等锁期间另一线程可能已创建
            if key in self:
                return dict.__getitem__(self, key)
            return defaultdict.__missing__(self, key)

    def __setitem__(self, key, value):
        """写操作加锁，防止并发覆盖。"""
        with self._write_lock:
            super().__setitem__(key, value)

    def __delitem__(self, key):
        """删除操作加锁。"""
        with self._write_lock:
            super().__delitem__(key)

    def write_lock(self):
        """返回写操作锁上下文管理器，用于原子性的读改写复合操作。"""
        import contextlib
        @contextlib.contextmanager
        def _ctx():
            with self._write_lock:
                yield self
        return _ctx()


# ═══ 全局状态 ═══
# 清单 2.5：会话级 defaultdict 全部换为 LockedDefaultDict（竞态根因见类 docstring）。
active_sessions: dict[str, "monitor.monitored_agent.MonitoredSession"] = {}
session_messages: dict[str, list[dict]] = LockedDefaultDict(list)
session_status: dict[str, str] = {}
session_cancel: dict[str, bool] = {}
session_interj: dict[str, "queue.Queue"] = LockedDefaultDict(queue.Queue)  # 人类插话队列（线程安全）
session_pause: dict[str, threading.Event] = {}                             # 暂停事件
session_strategy: dict[str, dict] = {}                                     # 会话级协作策略
session_mod_pass: dict[str, int] = LockedDefaultDict(int)                  # 主持人【转交】次数（不消耗干预预算）
session_wrapup_sent: dict[str, bool] = LockedDefaultDict(bool)             # 兜底收尾指令已注入
session_alldone_sent: dict[str, bool] = LockedDefaultDict(bool)            # 全部任务完成→收尾指令已注入
session_interj_pending: dict[str, int] = LockedDefaultDict(int)            # 排队中未被消费的插话数
session_ops: dict[str, "queue.Queue"] = LockedDefaultDict(queue.Queue)     # 看板操作通知队列
session_mod_name: dict[str, str] = {}                                      # 会话主持人显示名（注入用）
session_mention_queue: dict[str, list] = LockedDefaultDict(list)           # @提及排队（backend 列表）
session_pending_files: dict[str, list] = LockedDefaultDict(list)           # 空闲期上传待注入的文件文本
session_pre_context: dict[str, list] = LockedDefaultDict(list)             # N21/N24：开场前预置的上下文
                                                                           # [{label,text}] 一次性消费（Fork 承接摘要 /
                                                                           # 知识库总结注入），与 pending_files 同生命周期
session_directives: dict[str, "queue.Queue"] = LockedDefaultDict(queue.Queue)  # 强制指令队列（最高优先级）
session_retry: dict[str, list] = LockedDefaultDict(list)                   # N4：人类点名的「重试该成员」队列（backend 列表，
                                                                           # 消费时重置该成员失败计数，否则 _next_mention 的
                                                                           # P0-1 守卫会把失败 ≥3 次的成员直接跳过 → 重试失效）
session_excluded: dict[str, list] = LockedDefaultDict(list)                # 2026-10-02 用户反馈：人类「踢出该成员」队列
                                                                           # （alias/backend 列表）——运行中即时移出本场讨论，
                                                                           # 不等重试、不等连续失败 3 次自动淘汰
session_generation: dict[str, int] = LockedDefaultDict(int)                # C1：运行代际令牌（旧线程检测过期即退出）
session_threads: dict[str, "threading.Thread"] = {}                        # 群聊线程句柄（审计复核#27：优雅关闭逐一 join）
session_last_activity: dict[str, float] = {}                               # 会话最后活动时间（消息/流式 token 落点，
                                                                           # 看门狗按「无活动时长」判断，见 engine/grouprun）
task_boards: dict = {}                                                     # 任务看板

# 跨线程读改写计数的互斥锁（CPython 单操作原子，但 += 是读改写，需要锁）
state_lock = threading.Lock()

# P2-5（2026-12-17）：测试隔离——此前硬编码项目根，测试进程内上传会真实写进
# 生产 <root>/uploads/<test-sid>/（发布门禁审核 P2-5）。生产默认不变。
UPLOAD_DIR = Path(os.environ["UPLOAD_DIR"]) if os.environ.get("UPLOAD_DIR") \
    else Path(__file__).parent / "uploads"


def _locked_incr(d: dict, k, delta: int = 1) -> int:
    with state_lock:
        d[k] = d.get(k, 0) + delta
        return d[k]


# ═══ SSE 事件驱动基础设施（环形缓冲 + 订阅者扇出 + 单调序号）═══
# 断线落后超过窗口时引导客户端全量回放（审计修复#7）
sse_buffers: dict[str, deque] = LockedDefaultDict(lambda: deque(maxlen=SSE_BUFFER_MAX))
sse_subscribers: dict[str, set] = LockedDefaultDict(set)
sse_seq: dict[str, int] = LockedDefaultDict(int)


def push_sse(sid: str, event: str, data: dict):
    """向会话所有 SSE 订阅者扇出事件。

    事件循环线程可直接调用；群聊线程必须经 chat_engine.threadsafe_emit 调用。
    每帧带单调递增 id，环形缓冲供断线重连回放。
    """
    with state_lock:
        seq = sse_seq[sid] + 1
        sse_seq[sid] = seq
        frame = {"id": seq, "event": event, "data": data, "timestamp": time.time()}
        sse_buffers[sid].append(frame)
        subscribers = list(sse_subscribers.get(sid, ()))
    for q in subscribers:
        if q.full():
            try:
                q.get_nowait()  # 慢消费者：丢最旧帧，重连时可经环形缓冲补齐
            except Exception:
                pass
        try:
            q.put_nowait(frame)
        except Exception:
            pass


# ═══ 跨线程 SSE 推送（2026-10-13 修复 P1-16）═══
# 订阅者队列是 asyncio.Queue（在事件循环线程创建），非线程安全：从 FastAPI 线程池
# （同步 def 处理器）直接调用 push_sse 会跨线程操作 asyncio future——轻则唤醒丢失
# （帧要等 5s 心跳才被取走），重则破坏 future 状态。此入口统一经
# loop.call_soon_threadsafe 回到事件循环线程执行真正的扇出。
MAIN_LOOP = None


def set_main_loop(loop) -> None:
    """启动时登记事件循环（server.py lifespan 调用）。"""
    global MAIN_LOOP
    MAIN_LOOP = loop


def push_sse_threadsafe(sid: str, event: str, data: dict) -> None:
    """从**非事件循环线程**推送 SSE 的安全入口（同步 def 处理器/后台线程用）。"""
    loop = MAIN_LOOP
    if loop is None or loop.is_closed():
        # 循环未就绪或已关闭（进程退出中）：只写环形缓冲由重连回放兜底，
        # 不能静默丢帧却假装已推送。
        try:
            with state_lock:
                seq = sse_seq[sid] + 1
                sse_seq[sid] = seq
                sse_buffers[sid].append({"id": seq, "event": event, "data": data,
                                         "timestamp": time.time()})
        except Exception as e:
            _logw = logging.getLogger("state")
            _logw.warning("SSE 缓冲写入失败（%s）: %s", sid, str(e)[:80])
        return
    try:
        loop.call_soon_threadsafe(push_sse, sid, event, data)
    except RuntimeError:
        pass  # 循环正在关闭：同上，缓冲写入已由调用方接受丢失语义
