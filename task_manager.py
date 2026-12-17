"""
任务拆解看板 — dispatch 模式结构化任务管理
内存为权威状态，task_items 表做持久化（异步写入，不阻塞群聊链路）
"""
import json
import threading
import time
from typing import Optional

from monitor.db import async_write, parse_json_field, query

# 任务状态机
TASK_PENDING = "pending"        # 待分配
TASK_RUNNING = "in_progress"    # 进行中
TASK_DONE = "done"              # 完成
TASK_FAILED = "failed"          # 失败
VALID_STATUS = {TASK_PENDING, TASK_RUNNING, TASK_DONE, TASK_FAILED}

VALID_PRIORITY = {"high", "medium", "low"}

# 主持人在群聊中输出这些标记，由消息回调解析并更新看板
# 例: 【任务-2-完成】
TASK_MARKER_FORMAT = "【任务-{tid}-{status}】"
TASK_STATUS_CN = {"done": "完成", "failed": "失败", "in_progress": "进行中", "pending": "未开始"}  # 第十轮 UX 修复（丙-8）


# ═══ N23 改版：讨论结束后的「待办候选」（抽取值，人工确认后才进看板）═══
# 存库而非只放内存：页面刷新/进程重启后，主持人那条「导出待办」消息上的按钮仍然可用。

def save_todo_candidates(session_id: str, tasks: list, model: str = "") -> bool:
    """保存本会话的待办候选（整体替换，status 重置为 pending）。"""
    import json as _json
    import time as _time
    from monitor.db import sync_write
    return sync_write(
        "INSERT OR REPLACE INTO session_todos "
        "(session_id, tasks_json, status, model, created_at, updated_at) "
        "VALUES (?,?,'pending',?,COALESCE((SELECT created_at FROM session_todos WHERE session_id=?),?),?)",
        (session_id, _json.dumps(tasks or [], ensure_ascii=False), model,
         session_id, _time.time(), _time.time()))


def get_todo_candidates(session_id: str) -> dict:
    """读本会话的待办候选；没有返回 {}。"""
    try:
        rows = query("SELECT * FROM session_todos WHERE session_id=?", (session_id,))
    except Exception:
        return {}
    if not rows:
        return {}
    d = dict(rows[0])
    # 清单 1.4：解析失败记日志 + 保留原始串（不再伪装成空任务列表）
    d["tasks"] = parse_json_field(d.get("tasks_json"), [], source="session_todos.tasks_json")
    return d


def mark_todo_created(session_id: str) -> bool:
    """标记候选已导出（按钮随即变「已导出」，避免重复建任务）。"""
    import time as _time
    from monitor.db import sync_write
    return sync_write("UPDATE session_todos SET status='created', updated_at=? WHERE session_id=?",
                      (_time.time(), session_id))


class TaskBoard:
    """会话级任务看板：拆解结果 + 状态跟踪"""

    def __init__(self, sid: str):
        self.sid = sid
        self.tasks: dict[int, dict] = {}   # id -> {id,title,description,assignee,priority,status,created_at,updated_at}
        self._lock = threading.Lock()      # C4：跨线程读改写互斥（管理员操作 vs 群聊线程标记解析）

    # ===== 查询 =====

    def to_list(self) -> list[dict]:
        # 2026-10-06 审查修复：读迭代此前不加锁（管理员读 vs 群聊线程写会竞态，
        # dict 变更中迭代可致 RuntimeError）——与写路径同锁。
        with self._lock:
            return [dict(t) for t in sorted(self.tasks.values(), key=lambda t: t["id"])]

    def get(self, tid: int) -> Optional[dict]:
        with self._lock:
            t = self.tasks.get(tid)
            return dict(t) if t else None

    def counts(self) -> dict:
        with self._lock:
            c = {"pending": 0, "in_progress": 0, "done": 0, "failed": 0}
            for t in self.tasks.values():
                c[t["status"]] = c.get(t["status"], 0) + 1
            return c

    def is_finished(self) -> bool:
        """可收尾判定：**全部**子任务均已完成（done）——2026-10-03 用户反馈修复。

        此前判定为「全部终态（done/failed）且至少一个 done」，即把 failed 当终态。
        但协议里【任务-N-失败】首先是**退回重做**信号（派发提示词规则 5②③：退回时
        输出【任务-N-失败】，重新派发时输出【任务-N-进行中】，「失败→进行中」是合法
        退回路径）。实测会话 7edb386c079f：任务-5 被退回的那条消息（末行
        【任务-5-失败】）即触发本判定 → 立刻注入「所有子任务均已完成，请汇总」并推
        all_done —— 与「退回重做」直接冲突（该任务随后确实重做并完成）。

        修正：收尾只看「全部完成」；失败项视为「重做在途 / 未通过」，收尾交由主持人
        自身规则 6（所有子任务进入终态后汇总）或干预预算兜底。
        """
        # 2026-10-13（P1-5）：本方法是唯一不持锁的读接口——群聊线程在
        # engine/groupchat_run.py 的 _task_board_update 里调用它，而管理端的
        # add/update/remove/replace_all 在事件循环线程持 self._lock 写同一个 dict。
        # 无锁迭代会抛 RuntimeError: dictionary changed size during iteration
        # （被调用方的 except 吞掉 → 收尾指令静默丢失）。
        with self._lock:
            t = self.tasks
            if not t:
                return False
            return all(x["status"] == TASK_DONE for x in t.values())

    def finalize_incomplete(self, fallback_status: str = TASK_FAILED) -> list[dict]:
        """会话结束时把 in_progress（进行中）任务批量收尾为终态（第十轮 UX 修复·丙-8：
        pending「未开始」的任务保持原状——此前被一并标成「失败」是误导）。

        用户反馈修复：会话已 ended 但 task_items 表中 in_progress 任务一直停留，
        右侧看板显示"进行中"。会话结束意味着任务执行链路终止，未完成项必须
        收尾为终态。返回变更后的任务列表（供 SSE task_update 帧同步给前端）。
        """
        if fallback_status not in (TASK_DONE, TASK_FAILED):
            fallback_status = TASK_FAILED
        changed = []
        with self._lock:
            now = time.time()
            for t in self.tasks.values():
                # 第十轮 UX 修复（丙-8）：pending（未开始）不再被当「失败」收尾——从未
                # 开始的任务显示为失败是误导；只收 in_progress
                if t["status"] in (TASK_DONE, TASK_FAILED, TASK_PENDING):
                    continue
                t["status"] = fallback_status
                t["updated_at"] = now
                async_write(
                    """UPDATE task_items SET status=?, updated_at=? WHERE session_id=? AND id=?""",
                    (fallback_status, now, self.sid, t["id"]))
                changed.append(dict(t))
        return changed

    # ===== 写入 =====

    def replace_all(self, tasks: list[dict]):
        """整体替换（任务拆解结果落盘），非法项被跳过"""
        now = time.time()
        cleaned = []
        for t in tasks:
            try:
                tid = int(t["id"])
            except (KeyError, TypeError, ValueError):
                continue
            status = t.get("status") or TASK_PENDING
            priority = t.get("priority") or "medium"
            try:
                deps = [int(d) for d in (t.get("depends_on") or [])]
            except (TypeError, ValueError):
                deps = []
            cleaned.append({
                "id": tid,
                "title": str(t.get("title") or f"任务{tid}"),
                "description": str(t.get("description") or ""),
                "assignee": str(t.get("assignee") or ""),
                "priority": priority if priority in VALID_PRIORITY else "medium",
                "depends_on": deps,
                "status": status if status in VALID_STATUS else TASK_PENDING,
                "created_at": now,
                "updated_at": now,
            })
        # L5：整体重绑同样取锁——与事件循环线程的 update/remove（持锁）互斥，
        # 否则锁内修改可能被整体重绑覆盖丢失
        # D-4 修复：DELETE + 逐条重建也移进锁内——此前内存在锁内替换、库在锁外
        # 重建，窗口期内其他线程的 update 会先落库再被 DELETE 抹掉 → 内存有库里无。
        # _insert_db 走 async_write（非阻塞入队），锁内调用不会拖住事件循环。
        with self._lock:
            self.tasks = {t["id"]: t for t in cleaned}
            async_write("DELETE FROM task_items WHERE session_id=?", (self.sid,))
            for t in cleaned:
                self._insert_db(t)

    def add(self, title: str, description: str = "", assignee: str = "",
            priority: str = "medium", depends_on: list = None,
            status: str = TASK_PENDING) -> Optional[dict]:
        """N23：追加一条任务（此前只有 replace_all 全量替换，无法单条新增）。

        id 是**会话内自增**（主键是 (session_id, id)），取现有最大值 +1。
        注意不能用 `replace_all(to_list() + [new])` 代替：那会把所有任务的
        created_at 重写成当前时间，也会把全表删了重插。
        """
        title = str(title or "").strip()
        if not title:
            return None
        with self._lock:
            next_id = max(self.tasks.keys()) + 1 if self.tasks else 1
            now = time.time()
            t = {
                "id": next_id,
                "title": title[:80],
                "description": str(description or "")[:500],
                "assignee": str(assignee or ""),
                "priority": priority if priority in VALID_PRIORITY else "medium",
                "depends_on": [int(d) for d in (depends_on or [])
                               if str(d).lstrip("-").isdigit()],
                "status": status if status in VALID_STATUS else TASK_PENDING,
                "created_at": now,
                "updated_at": now,
            }
            self.tasks[next_id] = t
            self._insert_db(t)
            return dict(t)

    def mark(self, tid: int, status: str) -> Optional[dict]:
        """按协议串标记任务状态，返回变更后的任务（未变更/被拒绝返回 None）。

        ⚠️ **已完成的任务不允许被改回「进行中」**（实测 bug，会话 bc517b5a）：
        主持人派发时会写「…完成后请输出【任务-1-完成】」这类**给成员的要求**，
        紧接着输出【任务-1-进行中】作为真实状态。解析器按出现顺序处理，
        后一个覆盖前一个 → 已完成的任务被改回进行中 → 会话结束时
        finalize_incomplete 把它收尾成 failed → 看板显示 0/4。

        护栏只挡「成功 → 进行中」这一种降级：failed → in_progress 是合法的
        「退回重做」路径，必须保留。人工修正走 update()（后台/看板按钮），不受此限。
        """
        with self._lock:
            t = self.tasks.get(tid)
            if not t or status not in VALID_STATUS:
                return None
            if t["status"] == status:
                return None
            if t["status"] == TASK_DONE and status == TASK_RUNNING:
                return None          # 拒绝把已完成的降级回进行中（见上面的实测记录）
            t["status"] = status
            t["updated_at"] = time.time()
            async_write(
                """UPDATE task_items SET status=?, updated_at=? WHERE session_id=? AND id=?""",
                (status, t["updated_at"], self.sid, tid))
            return dict(t)

    def update(self, tid: int, **fields) -> Optional[dict]:
        """P1-6：更新任务字段（status/assignee/priority/title/description），返回变更后的任务"""
        with self._lock:
            return self._update_locked(tid, **fields)

    def _update_locked(self, tid: int, **fields) -> Optional[dict]:
        t = self.tasks.get(tid)
        if not t:
            return None
        changed = False
        for k, v in fields.items():
            if v is None or k not in ("status", "assignee", "priority", "title", "description"):
                continue
            if k == "status" and v not in VALID_STATUS:
                continue
            if k == "priority" and v not in VALID_PRIORITY:
                continue
            new_val = str(v).strip() if k in ("assignee", "title", "description") else v
            if t.get(k) != new_val:
                t[k] = new_val
                changed = True
        if not changed:
            return None
        t["updated_at"] = time.time()
        async_write(
            """UPDATE task_items SET status=?, assignee=?, priority=?, title=?, description=?, updated_at=?
               WHERE session_id=? AND id=?""",
            (t["status"], t["assignee"], t["priority"], t["title"], t["description"],
             t["updated_at"], self.sid, tid))
        return dict(t)

    def remove(self, tid: int) -> bool:
        """P1-6：删除任务"""
        with self._lock:
            if tid not in self.tasks:
                return False
            del self.tasks[tid]
            async_write("DELETE FROM task_items WHERE session_id=? AND id=?", (self.sid, tid))
            return True

    def _insert_db(self, t: dict):
        async_write(
            """INSERT OR REPLACE INTO task_items
               (id, session_id, title, description, assignee, priority, depends_on, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (t["id"], self.sid, t["title"], t["description"], t["assignee"],
             t["priority"], json.dumps(t.get("depends_on") or []), t["status"],
             t["created_at"], t["updated_at"]))

    # ===== 恢复 =====

    def load_from_db(self):
        """从 task_items 恢复（会话回看时用）"""
        rows = query("SELECT * FROM task_items WHERE session_id=? ORDER BY id", (self.sid,))
        tasks = {}
        for r in rows:
            # 清单 1.4：解析失败记日志 + 保留原始串
            deps = parse_json_field(r["depends_on"], [], source="task_items.depends_on")
            tasks[r["id"]] = {"id": r["id"], "title": r["title"], "description": r["description"],
                              "assignee": r["assignee"], "priority": r["priority"],
                              "depends_on": deps, "status": r["status"],
                              "created_at": r["created_at"], "updated_at": r["updated_at"]}
        with self._lock:
            self.tasks = tasks

    def clear(self):
        with self._lock:
            self.tasks = {}
        async_write("DELETE FROM task_items WHERE session_id=?", (self.sid,))
