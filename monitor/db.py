"""
监控系统数据库层 — SQLite 存储
所有监控数据通过异步队列写入，不阻塞主链路
"""
import os
import sqlite3
import json
import threading
import time
import uuid
import logging
from datetime import datetime
from pathlib import Path
from queue import Queue

# L-3 修复：模块级 logger（此前 print 17 处未迁移）
_logger = logging.getLogger(__name__)

# DB 路径：默认仓库根的 monitor_data.db。
# MONITOR_DB_PATH 供**测试**指向临时库，从根上解掉「测试直接写生产库」这条技术债——
# 此前测试只能靠 finally 清理，进程被强杀就留下残留行（list_sessions 里那段
# GLOB 过滤注释「历史测试污染等残留行」就是被这个坑过的痕迹）。生产不设该变量。
DB_PATH = Path(os.getenv("MONITOR_DB_PATH") or
               (Path(__file__).parent.parent / "monitor_data.db"))

# 审计复核#16：写队列有界（此前无界队列 put(block=False) 永不失败，
# 注释声称的「队列满丢弃」分支不可达；毒项可无限自旋拖垮写入链路）
WRITE_QUEUE_MAXSIZE = 2000
_write_queue = Queue(maxsize=WRITE_QUEUE_MAXSIZE)
_dropped_writes = 0
_dropped_writes_lock = threading.Lock()
_conn_local = threading.local()

# 2026-10-13（P1-32）：重试 3 次仍失败、最终丢弃的条数（此前只 print 一行，
# 与「队列满丢弃」共用一个计数器都没有，运维无从判断「监控数据在丢」）
_failed_writes = 0
_failed_writes_lock = threading.Lock()

# 2026-10-13（P1-31）：写线程是否已关闭——shutdown() 送哨兵后写线程退出，此后
# async_write 仍能入队并返回 True，导致关服过程中的写入静默永久丢失（指标还显示 0）
_writer_stopped = False

# 2026-10-13（P1-30）：init_db 并发保护——两线程同时进入且版本未 applied 时迁移
# 会执行两次（ADD COLUMN 抛 duplicate column、schema_migrations 抛 IntegrityError），
# 异常冒出 MonitoredSession.__init__ 让用户拿到 500。_initialized 只在成功后置位，
# 且记录已初始化的库路径（测试会改写 DB_PATH 后重新 init_db，路径变则重跑）。
_init_lock = threading.Lock()
_initialized = False
_initialized_path = None


def _chmod_db_private() -> None:
    """2026-10-13（P1-42）：把库文件（含 -wal / -shm）收窄为 0600。

    此前建库默认 0644，而 model_configs 可能写入 api_key 明文（.env 本身是 0600）
    ——同机其它 OS 用户可直接读走 Key。
    失败仅告警（Windows / 只读挂载 / 非本用户文件等），绝不阻断启动。
    """
    for _p in (Path(DB_PATH), Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm")):
        try:
            if _p.exists():
                os.chmod(_p, 0o600)
        except OSError as e:
            _logw = logging.getLogger("monitor.db")
            _logw.warning("收紧库文件权限失败（%s）: %s", _p.name, e)


def _get_conn():
    if not hasattr(_conn_local, "conn") or _conn_local.conn is None:
        _conn_local.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        _conn_local.conn.row_factory = sqlite3.Row
        # 审计复核第二轮：busy_timeout 先于 journal_mode——多线程冷启动并发建连
        # 且库正被写锁时，journal_mode pragma 可能直接抛 database is locked
        _conn_local.conn.execute("PRAGMA busy_timeout=5000")  # P1-12：锁定等待 5s
        _conn_local.conn.execute("PRAGMA journal_mode=WAL")
        _conn_local.conn.execute("PRAGMA synchronous=NORMAL")
        # 2026-10-13（P1-42）：建连即收紧库文件权限（含 WAL 模式落盘的文件）
        _chmod_db_private()
    return _conn_local.conn


def parse_json_field(raw, default, source: str = ""):
    """JSON 文本列解析（清单 1.4）：失败时**不再静默置空**。

    此前各调用点解析失败一律回落成 [] / {}，与「本来就没值」无法区分——
    JSON 列损坏会被伪装成空配置（掩码 Key 全量还原失败等）。
    现在失败时记日志并**保留原始串**，让损坏可见；调用方若要求特定类型，
    需自行断言并校验返回类型。
    """
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        # 2026-10-06 审查修复：原始串可能含 api_key 等敏感 JSON——打印前先脱敏
        try:
            from redact import scrub_credentials as _scrub
            _safe = _scrub(str(raw))[:120]
        except Exception:
            _safe = "<(脱敏失败，不显示原文)>"
        _logw = logging.getLogger("monitor.db")
        _logw.warning("JSON 列解析失败（%s），保留原始串: %s", source or "未标注来源", _safe)
        return raw


def _col_exists(conn, table: str, column: str) -> bool:
    """判断列是否已存在（幂等迁移用）"""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    return column in cols


def _dedupe_agent_health(conn) -> bool:
    """P0-CRIT：迁移前清理 agent_health 中 (agent_name, session_id) 重复行，保留最新心跳。

    E-3 修复：返回是否成功——去重失败（吞异常）时调用方必须**跳过建唯一索引**，
    否则重复行会让 CREATE UNIQUE INDEX 抛 IntegrityError，init_db 崩溃且根因被吞。
    """
    try:
        # 旧表可能不存在 session_id 列；此时按 agent_name 去重
        cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_health)").fetchall()]
        has_session = "session_id" in cols
        if has_session:
            conn.execute("""
                DELETE FROM agent_health
                WHERE rowid IN (
                    SELECT rowid FROM (
                        SELECT rowid,
                               ROW_NUMBER() OVER (
                                   PARTITION BY agent_name, COALESCE(session_id, '')
                                   ORDER BY last_heartbeat DESC, rowid DESC
                               ) AS rn
                        FROM agent_health
                    ) WHERE rn > 1
                )
            """)
        else:
            conn.execute("""
                DELETE FROM agent_health
                WHERE rowid IN (
                    SELECT rowid FROM (
                        SELECT rowid,
                               ROW_NUMBER() OVER (
                                   PARTITION BY agent_name
                                   ORDER BY last_heartbeat DESC, rowid DESC
                               ) AS rn
                        FROM agent_health
                    ) WHERE rn > 1
                )
            """)
        conn.commit()
        return True
    except Exception as e:
        _logw = logging.getLogger("monitor.db")
        _logw.warning("agent_health 去重失败: %s", e)
        return False


def _migrate(conn, applied: set, version: int, steps: list):
    """幂等迁移执行器：steps 为 (sql) 或 (table, column, sql) 元组列表"""
    if version in applied:
        return
    # 2026-10-13（P1-30）：迁移步与版本号写入放进同一事务（失败整体回滚、不会留下
    # 「列已加、版本未记」的半截状态）；版本号改 INSERT OR IGNORE 并同步 applied，
    # 并发/重跑时不再抛 IntegrityError 冒到 init_db 调用方。
    with conn:
        for step in steps:
            if len(step) == 3:
                table, column, sql = step
                if not _col_exists(conn, table, column):
                    conn.execute(sql)
            else:
                conn.execute(step[0])
        conn.execute("INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?,?)",
                     (version, time.time()))
    applied.add(version)


def init_db():
    """2026-10-13（P1-30）：加锁 + 成功后短路。

    并发调用（create_session 在事件循环线程、fork_session 在线程池）此前会同时
    跑完整个迁移链；现改为串行，且只在**成功**后置 _initialized。
    以 DB_PATH 为键：测试改写 MONITOR_DB_PATH/DB_PATH 后重新 init_db 仍会重跑。
    """
    global _initialized, _initialized_path
    with _init_lock:
        if _initialized and _initialized_path == str(DB_PATH):
            return
        _init_db_locked()
        _initialized = True
        _initialized_path = str(DB_PATH)


def _init_db_locked():
    """init_db 的实现体（调用方必须持 _init_lock）。"""
    conn = _get_conn()
    conn.executescript("""
    -- 会话表
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        name TEXT,
        backend TEXT,
        model TEXT,
        created_at REAL,
        ended_at REAL,
        deleted_at REAL,
        agent_count INTEGER DEFAULT 0,
        total_rounds INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active',
        pinned INTEGER NOT NULL DEFAULT 0,   -- N10：置顶（migration 15 为存量库补列）
        mode TEXT NOT NULL DEFAULT ''   -- 会话模式（migration 22；用户消息模式标签的回放侧权威）
    );

    -- 消息流水表 (核心)
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT,
        content_length INTEGER DEFAULT 0,
        timestamp REAL NOT NULL,
        round_num INTEGER DEFAULT 0,
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        llm_latency_ms REAL DEFAULT 0,
        total_latency_ms REAL DEFAULT 0,
        tool_calls TEXT,
        is_pruned INTEGER DEFAULT 0,
        display_name TEXT DEFAULT '',  -- B1-2：消息显示名（回放按显示名展示，不泄露底层身份）
        FOREIGN KEY (session_id) REFERENCES sessions(id)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id);
    CREATE INDEX IF NOT EXISTS idx_msg_agent ON messages(session_id, agent_name);
    CREATE INDEX IF NOT EXISTS idx_msg_time ON messages(timestamp);

    -- 发言轮次统计
    CREATE TABLE IF NOT EXISTS speaker_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        round_num INTEGER NOT NULL,
        message_count INTEGER DEFAULT 0,
        total_chars INTEGER DEFAULT 0,
        is_silent INTEGER DEFAULT 0,
        UNIQUE(session_id, agent_name, round_num)
    );

    -- 群聊发言选择日志
    CREATE TABLE IF NOT EXISTS speaker_selection (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        round_num INTEGER NOT NULL,
        selected_agent TEXT NOT NULL,
        selection_method TEXT,
        candidates TEXT,
        reason TEXT,
        timestamp REAL
    );

    -- Token 消耗表 (按维度统计)
    CREATE TABLE IF NOT EXISTS token_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        model TEXT,
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        cost_rmb REAL DEFAULT 0.0,
        timestamp REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_token_session ON token_usage(session_id);

    -- LLM 调用链路
    CREATE TABLE IF NOT EXISTS llm_traces (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        model TEXT,
        prompt_length INTEGER,
        system_prompt_length INTEGER,
        temperature REAL,
        retry_count INTEGER DEFAULT 0,
        latency_ms REAL,
        status TEXT,
        error_msg TEXT,
        timestamp REAL
    );

    -- Agent 心跳 / 健康
    -- P0-CRIT：按 (agent_name, session_id) 唯一，支持同名 Agent 跨会话
    CREATE TABLE IF NOT EXISTS agent_health (
        agent_name TEXT NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        last_heartbeat REAL,
        status TEXT DEFAULT 'alive',
        error_count INTEGER DEFAULT 0,
        timeout_count INTEGER DEFAULT 0,
        crash_count INTEGER DEFAULT 0,
        UNIQUE(agent_name, session_id)
    );
    CREATE INDEX IF NOT EXISTS idx_health_agent ON agent_health(agent_name);

    -- API 依赖状态
    CREATE TABLE IF NOT EXISTS api_status (
        backend TEXT PRIMARY KEY,
        total_calls INTEGER DEFAULT 0,
        success_calls INTEGER DEFAULT 0,
        error_calls INTEGER DEFAULT 0,
        rate_limit_count INTEGER DEFAULT 0,
        timeout_count INTEGER DEFAULT 0,
        avg_latency_ms REAL DEFAULT 0,
        last_updated REAL
    );

    -- 安全 / 拦截日志
    CREATE TABLE IF NOT EXISTS safety_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        agent_name TEXT,
        check_type TEXT,
        content_snippet TEXT,
        risk_level TEXT,
        action TEXT,
        timestamp REAL
    );

    -- 异常行为日志
    CREATE TABLE IF NOT EXISTS anomaly_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        agent_name TEXT,
        anomaly_type TEXT,
        detail TEXT,
        severity TEXT DEFAULT 'warning',
        timestamp REAL
    );

    -- 审计日志
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        target TEXT,
        detail TEXT,
        operator TEXT DEFAULT 'system',
        timestamp REAL NOT NULL
    );

    -- 告警记录
    CREATE TABLE IF NOT EXISTS alerts (
        id TEXT PRIMARY KEY,
        alert_code TEXT DEFAULT '',
        alert_type TEXT NOT NULL,
        level TEXT NOT NULL,
        title TEXT,
        detail TEXT,
        source TEXT,
        is_resolved INTEGER DEFAULT 0,
        created_at REAL,
        resolved_at REAL
    );

    -- 话题跟踪
    CREATE TABLE IF NOT EXISTS topic_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        round_num INTEGER,
        detected_topic TEXT,
        topic_shift INTEGER DEFAULT 0,
        repetition_score REAL DEFAULT 0.0,
        timestamp REAL
    );

    -- ★ 模型配置表（管理员自定义模型名称/API Key）
    CREATE TABLE IF NOT EXISTS model_configs (
        id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        api_key TEXT NOT NULL DEFAULT '',
        base_url TEXT DEFAULT '',
        model_name TEXT DEFAULT '',
        icon TEXT DEFAULT '🤖',
        color TEXT DEFAULT '#888888',
        specialty TEXT DEFAULT '',
        persona TEXT DEFAULT '',
        custom_prompt TEXT DEFAULT '',
        capability TEXT DEFAULT '',
        cost TEXT DEFAULT '',
        temperature REAL,
        is_enabled INTEGER DEFAULT 1,
        sort_order INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL
    );

    -- ★ 会话文件（P0-3：上传元数据）
    CREATE TABLE IF NOT EXISTS session_files (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        filename TEXT NOT NULL,
        ext TEXT,
        size_bytes INTEGER DEFAULT 0,
        stored_path TEXT,
        text_preview TEXT,
        uploaded_at REAL
    );
    CREATE INDEX IF NOT EXISTS idx_file_session ON session_files(session_id);

    -- ★ 会话级协作策略（P2-7：重启恢复）
    CREATE TABLE IF NOT EXISTS session_strategies (
        session_id TEXT PRIMARY KEY,
        moderator_interval INTEGER,
        moderator_max INTEGER,
        max_turns_per_agent INTEGER,
        max_total_messages INTEGER,
        max_rounds INTEGER,
        summary_chars INTEGER,
        history_messages INTEGER,
        updated_at REAL
    );

    -- ★ 全局设置（P2-7：全局默认策略等，JSON 值）
    CREATE TABLE IF NOT EXISTS global_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );

    -- ★ 任务拆解看板（dispatch 模式结构化任务）
    CREATE TABLE IF NOT EXISTS task_items (
        id INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        title TEXT,
        description TEXT,
        assignee TEXT,
        priority TEXT,
        depends_on TEXT DEFAULT '[]',
        status TEXT,
        created_at REAL,
        updated_at REAL,
        PRIMARY KEY (session_id, id)
    );
    CREATE INDEX IF NOT EXISTS idx_task_session ON task_items(session_id);

    -- ★ 知识库总结（scope: 'session' 单会话 | 'selection' 勾选组合总结）
    CREATE TABLE IF NOT EXISTS kb_summaries (
        scope TEXT NOT NULL DEFAULT 'session',
        session_id TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        model TEXT DEFAULT '',
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        status TEXT DEFAULT 'done',
        error_code TEXT DEFAULT '',
        source_count INTEGER DEFAULT 0,
        session_ids TEXT DEFAULT '[]',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (scope, session_id)
    );
    CREATE INDEX IF NOT EXISTS idx_kb_summary_session ON kb_summaries(session_id);

    -- 迁移版本记录
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at REAL
    );

    -- P1-13：按会话查询的高频表补索引
    -- （审计复核：此前位于 topic_log 建表之前——全新库上 executescript 报
    --   no such table 并整体中止，首次启动直接崩溃。移到全部建表之后。）
    CREATE INDEX IF NOT EXISTS idx_selection_session ON speaker_selection(session_id);
    CREATE INDEX IF NOT EXISTS idx_topic_session ON topic_log(session_id);
    CREATE INDEX IF NOT EXISTS idx_traces_session ON llm_traces(session_id);
    CREATE INDEX IF NOT EXISTS idx_safety_session ON safety_log(session_id);
    CREATE INDEX IF NOT EXISTS idx_anomaly_session ON anomaly_log(session_id);
    """)
    conn.commit()

    # ===== 幂等迁移（旧库升级）=====
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    _migrate(conn, applied, 1, [
        ("model_configs", "persona", "ALTER TABLE model_configs ADD COLUMN persona TEXT DEFAULT ''"),
        ("model_configs", "custom_prompt", "ALTER TABLE model_configs ADD COLUMN custom_prompt TEXT DEFAULT ''"),
    ])
    _migrate(conn, applied, 2, [
        ("model_configs", "capability", "ALTER TABLE model_configs ADD COLUMN capability TEXT DEFAULT ''"),
        ("model_configs", "cost", "ALTER TABLE model_configs ADD COLUMN cost TEXT DEFAULT ''"),
    ])
    # P0-B：temperature 可调（NULL=未设置，沿用通用默认）
    _migrate(conn, applied, 3, [
        ("model_configs", "temperature", "ALTER TABLE model_configs ADD COLUMN temperature REAL"),
    ])
    # 告警代码（分类定位问题用）
    _migrate(conn, applied, 4, [
        ("alerts", "alert_code", "ALTER TABLE alerts ADD COLUMN alert_code TEXT DEFAULT ''"),
    ])
    # v3 提示词：任务依赖关系
    _migrate(conn, applied, 5, [
        ("task_items", "depends_on", "ALTER TABLE task_items ADD COLUMN depends_on TEXT DEFAULT '[]'"),
    ])
    # 审计修复#27：按会话回放查询（ORDER BY timestamp）缺复合索引，万级消息时全表扫 sid 后排序
    _migrate(conn, applied, 6, [
        ("CREATE INDEX IF NOT EXISTS idx_msg_session_time ON messages(session_id, timestamp)",),
    ])
    # 知识库总结表
    _migrate(conn, applied, 7, [
        ("CREATE TABLE IF NOT EXISTS kb_summaries ("
         "scope TEXT NOT NULL DEFAULT 'session',"
         "session_id TEXT NOT NULL DEFAULT '',"
         "summary TEXT NOT NULL DEFAULT '',"
         "model TEXT DEFAULT '',"
         "input_tokens INTEGER DEFAULT 0,"
         "output_tokens INTEGER DEFAULT 0,"
         "status TEXT DEFAULT 'done',"
         "error_code TEXT DEFAULT '',"
         "source_count INTEGER DEFAULT 0,"
         "session_ids TEXT DEFAULT '[]',"
         "created_at REAL NOT NULL,"
         "updated_at REAL NOT NULL,"
         "PRIMARY KEY (scope, session_id))",),
        ("CREATE INDEX IF NOT EXISTS idx_kb_summary_session ON kb_summaries(session_id)",),
    ])
    # 勾选组合总结：记录所选会话成员（会话删除时联动清理 selection 行）
    _migrate(conn, applied, 8, [
        ("kb_summaries", "session_ids",
         "ALTER TABLE kb_summaries ADD COLUMN session_ids TEXT DEFAULT '[]'"),
    ])
    # B1-2：消息显示名（回放/历史接口按显示名展示，不再泄露底层身份）
    _migrate(conn, applied, 9, [
        ("messages", "display_name",
         "ALTER TABLE messages ADD COLUMN display_name TEXT DEFAULT ''"),
    ])
    # P0-CRIT：agent_health 去重 + 补 session_id NOT NULL + 唯一约束
    # 先清理重复行，避免创建唯一索引失败；幂等（无重复时不删除任何行）
    # 2026-10-13（P1-33）：列迁移**无条件**执行（_col_exists 本身幂等）——此前整段
    # 挂在 `if _dedupe_agent_health(conn)` 下，去重一旦失败（升级那刻库被占）连
    # ADD COLUMN session_id 一起跳过 → 老库 agent_health 永缺该列，health_checker
    # 的全部写入报 "no such column" 被写线程重试丢弃，心跳/失联检测静默全灭。
    _migrate(conn, applied, 10, [
        ("agent_health", "session_id",
         "ALTER TABLE agent_health ADD COLUMN session_id TEXT NOT NULL DEFAULT ''"),
    ])
    if _dedupe_agent_health(conn):
        # E-3：去重成功才建唯一索引；失败时跳过（留到下次启动重试），
        # 否则重复行会让 CREATE UNIQUE INDEX 抛 IntegrityError 崩掉 init_db。
        # 2026-10-13（P1-33）：独立版本号 27——10 已被老库标记 applied，若仍写在 10
        # 里，缺索引的老库永远不会再补。建索引失败只告警，绝不让 init_db 崩。
        try:
            _migrate(conn, applied, 27, [
                ("CREATE UNIQUE INDEX IF NOT EXISTS idx_health_agent_session ON agent_health(agent_name, session_id)",),
            ])
        except Exception as e:
            _logw = logging.getLogger("monitor.db")
            _logw.warning("agent_health 唯一索引创建失败（下次启动重试）: %s", e)
    # 软删除：记录删除时间，用于 30 天后物理清理
    _migrate(conn, applied, 11, [
        ("sessions", "deleted_at",
         "ALTER TABLE sessions ADD COLUMN deleted_at REAL"),
    ])

    # 2026-10-06 审查（migration 26）：audit_log(target) 索引 =====
    # 会话清理按 target DELETE（db.py:916），无索引时每次全表扫；审计表随使用增长。
    _migrate(conn, applied, 26, [
        ("CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target)",),
    ])

    # ===== N10：会话置顶（migration 15）=====
    # 会话列表按 pinned DESC, created_at DESC 排序；重命名不新增列（复用 name）。
    _migrate(conn, applied, 15, [
        ("sessions", "pinned",
         "ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
    ])

    # ===== N23 改版：讨论结束后的待办候选（migration 19）=====
    # ⚠️ migration 18 已随质检功能裁撤删除——该编号**永久废弃、不得复用**
    #（老库已把 18 标记为 applied，复用会让新迁移在老库上被静默跳过）。
    # 讨论结束时自动抽取「需要有人去做的事」，识别到才由主持人发一条带导出按钮的消息。
    # 候选存这里（而非内存），页面刷新/重启后按钮仍然可用；导出后置 status='created'。
    _migrate(conn, applied, 19, [
        ("CREATE TABLE IF NOT EXISTS session_todos ("
         "session_id TEXT PRIMARY KEY,"
         "tasks_json TEXT NOT NULL DEFAULT '[]',"
         "status TEXT NOT NULL DEFAULT 'pending',"
         "model TEXT DEFAULT '',"
         "created_at REAL,"
         "updated_at REAL)",),
    ])

    # ===== 技能徽标落库（migration 21；2026-09-26 第二轮复审 P2-3）=====
    # 消息调用了哪些 Skill（JSON 名单）——此前徽标只在实时帧挂载，
    # 刷新/切会话即消失；落库后回放路径可恢复徽标。
    _migrate(conn, applied, 21, [
        ("messages", "skills_json",
         "ALTER TABLE messages ADD COLUMN skills_json TEXT NOT NULL DEFAULT ''"),
    ])

    # ===== 会话模式落库（migration 22；2026-10-01 用户反馈）=====
    # 用户消息时间戳旁的模式标签（群聊/任务）此前只在实时路径生效——
    # 前端本地条目带 mode，刷新后 DB 回放不带，标签回退到「当前 UI 模式开关」，
    # 调派会话回看时错标「群聊」。sessions.mode 记录该会话最近一次运行模式，
    # 回放路径作为 msg.mode 缺失时的回落（POST /api/chat 每次开聊时刷新）。
    _migrate(conn, applied, 22, [
        ("sessions", "mode",
         "ALTER TABLE sessions ADD COLUMN mode TEXT NOT NULL DEFAULT ''"),
    ])

    # 2026-10-03 用户需求：模型级「推理强度」（三档：''/off=关闭不发送、medium=中、
    # max=Max）。OpenAI 标准参数 reasoning_effort：medium→"medium"、max→"high"；
    # 关闭=不发送该字段（对不支持的服务保持零影响）。
    _migrate(conn, applied, 23, [
        ("model_configs", "reasoning_effort",
         "ALTER TABLE model_configs ADD COLUMN reasoning_effort TEXT DEFAULT ''"),
    ])


    # ===== 批次六：Skill 管理（migration 17，清单 §7.4 两层模型）=====
    # skills = 素材层（导入的原始 SKILL.md）；session_skills = 会话级启用关系
    # （一场会话勾选一个集合，本会话全体成员共享，**不存在成员专属绑定**）。
    _migrate(conn, applied, 17, [
        ("CREATE TABLE IF NOT EXISTS skills ("
         "id TEXT PRIMARY KEY,"
         "name TEXT NOT NULL,"
         "description TEXT NOT NULL DEFAULT '',"
         "body TEXT NOT NULL DEFAULT '',"
         "source TEXT NOT NULL DEFAULT 'imported',"
         "license TEXT DEFAULT '',"
         "enabled INTEGER NOT NULL DEFAULT 1,"
         "fitness TEXT NOT NULL DEFAULT 'ok',"
         "fitness_note TEXT DEFAULT '',"
         "meta_json TEXT NOT NULL DEFAULT '{}',"
         "created_by TEXT DEFAULT '',"
         "created_at REAL,"
         "updated_at REAL)",),
        ("CREATE TABLE IF NOT EXISTS session_skills ("
         "session_id TEXT NOT NULL,"
         "skill_id TEXT NOT NULL,"
         "created_at REAL,"
         "PRIMARY KEY (session_id, skill_id))",),
        ("CREATE INDEX IF NOT EXISTS idx_session_skills_session "
         "ON session_skills(session_id)",),
    ])

    # ===== N11：人设模板 + 场景预设（migration 16）=====
    # 模板库（两层模型里的「模板层」）：可编辑的人设正文，按 scene 分组做场景预设，
    # model_hints 列出适用模型（空 = 全部启用模型）。ref_skill_id 为批次六（Skill
    # 素材层）预留 —— 届时模板可引用/改写某个 Skill 的正文，本轮不写入该列。
    _migrate(conn, applied, 16, [
        ("CREATE TABLE IF NOT EXISTS persona_templates ("
         "id TEXT PRIMARY KEY,"
         "name TEXT NOT NULL,"
         "body TEXT NOT NULL DEFAULT '',"
         "ref_skill_id TEXT DEFAULT '',"
         "model_hints TEXT NOT NULL DEFAULT '[]',"
         "scene TEXT DEFAULT '',"
         "created_at REAL,"
         "updated_at REAL)",),
        ("CREATE INDEX IF NOT EXISTS idx_persona_scene ON persona_templates(scene)",),
    ])

    # 2026-10-13（P1-42）：建库/迁移后再次收紧权限——-wal / -shm 是写事务后才落盘的，
    # 建连时刻可能还不存在（_get_conn 已 chmod 一次，这里兜住新出现的文件）。
    _chmod_db_private()


def restore_stale_sessions():
    """启动恢复：将上次进程遗留的 active 会话标记为 ended"""
    # 第十一轮修复（P3-18）：改 sync_write + 成功/失败都留日志（此前 async 无出口，
    # 恢复是否发生无任何痕迹；同步写也保证启动顺序确定）
    try:
        n = query("SELECT COUNT(*) AS c FROM sessions WHERE status='active'")
        n = int(n[0]["c"] or 0) if n else 0
        if sync_write("UPDATE sessions SET status='ended', ended_at=? WHERE status='active'",
                      (time.time(),)):
            _logger.warning(f"[Monitor] 启动恢复：{n} 个遗留 active 会话已收尾为 ended")
        else:
            _logger.warning("[Monitor] ⚠️ restore_stale_sessions 写入失败（存储暂不可用）")
    except Exception as e:
        _logger.warning(f"[Monitor] restore_stale_sessions 失败: {e}")
    # 2026-10-06 待核闭环：知识库总结的 running 残留——生成中进程被杀/重启后，
    # 组合状态永久停留「生成中」（前端一直转圈）。与 active 会话同法收尾为
    # failed；老库缺 kb_summaries 时静默跳过（尽力项，不阻断启动）。
    try:
        kr = query("SELECT COUNT(*) AS c FROM kb_summaries WHERE status='running'")
        kn = int(kr[0]["c"] or 0) if kr else 0
        if kn and sync_write("UPDATE kb_summaries SET status='failed', error_code='INTERNAL', "
                             "updated_at=? WHERE status='running'", (time.time(),)):
            _logger.warning(f"[Monitor] 启动恢复：{kn} 条残留 running 的知识库总结已标记 failed")
    except Exception:
        pass


# ===== 同步初始化（避免后台线程启动前的查询报 no such table）=====
init_db()

# ===== 异步写入 worker =====

def _count_failed_write(err, sql) -> int:
    """2026-10-13（P1-32）：最终失败计数 + 留痕，返回最新累计数。

    此前重试 3 次仍失败的条目只 print 一行就丢弃，`get_dropped_writes()` 也恒为 0
    ——「表结构缺列/主键冲突/锁超时导致监控一直写不进去」没有任何可读信号。
    每累计 100 条再打一条醒目日志（本模块不能反向依赖 AlertManager，会成环）。
    """
    global _failed_writes
    with _failed_writes_lock:
        _failed_writes += 1
        n = _failed_writes
    _logw = logging.getLogger("monitor.db")
    _logw.error("[Monitor DB Write Error] 写入最终失败，该条丢弃（累计 %s 条）: %s | SQL: %s",
                n, str(err)[:120], str(sql)[:100])
    if n % 100 == 0:
        _logw.warning("[Monitor DB] ⚠️ 监控写入累计最终失败 %s 条（表结构/锁/主键冲突，请查上面的 SQL 报错）", n)
    return n


def _flush_after_sentinel(conn) -> int:
    """2026-10-13（P1-39）：哨兵之后把队列里残留的条目尽力写完，返回执行条数。

    哨兵入队后写线程即将退出，但「shutdown 排空等待结束 → 置 _writer_stopped」这个
    竞态窗口里仍可能有条目入队；原实现遇到哨兵直接 break，这些条目既不执行也不
    告警（静默丢写）。此处有界地 drain 干净再退出。
    """
    done = 0
    for _ in range(WRITE_QUEUE_MAXSIZE + 200):
        try:
            sql, params = _write_queue.get_nowait()
        except Exception:
            break
        if sql is None:
            continue
        for attempt in range(3):
            try:
                conn.execute(sql, params)
                done += 1
                break
            except Exception as e:
                if attempt >= 2:
                    _count_failed_write(e, sql)
                else:
                    time.sleep(0.2 * (attempt + 1))
    try:
        conn.commit()
    except Exception as e:
        _logger.error(f"[Monitor DB Write Error] 哨兵后残留提交失败: {str(e)[:120]}")
    if done:
        _logger.warning(f"[Monitor DB] 关闭哨兵后补写残留条目 {done} 条（未静默丢弃）")
    return done


def _db_writer():
    """后台线程：从队列取数据写入 SQLite（P0-7：失败重试 3 次；§六：攒批提交）。

    此前每条 SQL 单独 commit——高写入时段 WAL 频繁涨破阈值，来回做 checkpoint
    拖慢全库。改为 drain 队列攒批（至多 200 条）后一次 commit，写入吞吐与
    WAL 压力同时改善；毒项处理保持「重试 3 次后丢弃并告警」（审计复核#16）。
    """
    while True:
        try:
            sql, params = _write_queue.get()
            if sql is None:
                break
            # §六：攒批提交——drain 队列至多 200 条后一次 commit。此前每条单独
            # commit，高写入时段 WAL 频繁涨破阈值、反复 checkpoint 拖慢全库。
            batch = [(sql, params)]
            for _ in range(199):
                try:
                    item = _write_queue.get_nowait()
                except Exception:
                    break
                batch.append(item)
                if item[0] is None:
                    break
            conn = _get_conn()
            # 2026-10-13（P1-39）：先判定本批含不含哨兵，再整批执行——原实现在循环里
            # 遇 None 直接 break，一旦哨兵落在批次中间，其后的条目既不出队执行也不
            # 回队（队列已取走）→ 静默丢写。
            stop = any(item[0] is None for item in batch)
            _batch_failed = 0  # P1-2 修复：批次内 SQL 执行失败计数
            for sql2, params2 in batch:
                if sql2 is None:
                    continue
                sql, params = sql2, params2
                for attempt in range(3):
                    try:
                        conn.execute(sql, params)
                        break
                    except Exception as e:
                        if attempt >= 2:
                            # 审计复核#16：重试 3 次仍失败 → 丢弃并打印告警，不再回队——
                            # 此前回队必然成功（无界队列）导致毒项「取→重试→回队」无限自旋，
                            # 持续空转并随队列增长拖慢后续写入
                            _count_failed_write(e, sql)
                            _batch_failed += 1
                        else:
                            time.sleep(0.2 * (attempt + 1))
            # P1-2 修复：批次提交失败条目数告警，避免调用方误以为全部成功
            if _batch_failed:
                _logger.warning("[Monitor DB] 本批次 %d 条 SQL 执行失败（已丢弃），"
                                "请检查 get_failed_writes()", _batch_failed)
            # 2026-11-29（MON-1 修复）：commit 此前在重试体系**之外**。
            # 硬失败（磁盘满 / 库文件损坏 / 库被删）时本批最多 200 条已出队写入
            # 全部丢失，且不进入 get_failed_writes()/get_dropped_writes() 任何计数
            # ——「监控数据在丢」这一核心信号完全失明，事故复盘无法察觉。
            # 现与 execute 同款重试；仍失败则计数 + rollback 复位，避免脏事务跨批累积。
            _committed = False
            for _ca in range(3):
                try:
                    conn.commit()
                    _committed = True
                    break
                except Exception as _ce:
                    if _ca >= 2:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        _count_failed_write(_ce, f"<batch commit failed, "
                                                 f"{len(batch) - _batch_failed} rows>")
                        _logger.error("[Monitor DB] 批次提交失败（已回滚，计入 "
                                      "failed_writes）: %s", str(_ce)[:120])
                    else:
                        time.sleep(0.2 * (_ca + 1))
            if not _committed:
                continue
            if stop:
                # 2026-10-13（P1-39）：哨兵不是「立即丢下队列」——把竞态窗口里仍在
                # 队列中的条目补齐后再退出
                _flush_after_sentinel(conn)
                break
        except Exception as e:
            _logger.error(f"[Monitor DB Write Error] {e}")


_writer_thread = threading.Thread(target=_db_writer, daemon=True)
_writer_thread.start()


def async_write(sql: str, params: tuple = ()) -> bool:
    """异步写入，不阻塞主链路。

    审计复核#16：队列满时丢弃并告警（有界队列 + 计数），
    避免监控写积压拖垮主链路；监控数据可丢，业务主链路不可卡。
    返回 True=已入队，False=已丢弃（队列满 / 写线程已 shutdown，调用方可据此返回 503）。
    """
    global _dropped_writes
    # 2026-10-13（P1-31）：写线程已 shutdown 时必须返回 False——此前照样入队并
    # 返回 True，而消费它的线程早已退出，条目永远留在队列里静默丢失（指标还是 0）
    if _writer_stopped:
        with _dropped_writes_lock:
            _dropped_writes += 1
            count = _dropped_writes
        if count <= 5 or count % 100 == 0:
            _logger.warning(f"[Monitor DB] 写线程已关闭，该条丢弃（累计 {count} 条）: "
                  f"{str(sql)[:80]}")
        return False
    try:
        _write_queue.put((sql, params), block=False)
        return True
    except Exception:
        with _dropped_writes_lock:
            _dropped_writes += 1
            count = _dropped_writes
        if count <= 5 or count % 100 == 0:
            _logger.warning(f"[Monitor DB] 写队列已满，该条丢弃（累计 {count} 条）: "
                  f"{str(sql)[:80]}")
        return False


def sync_write(sql: str, params: tuple = ()) -> bool:
    """同步写入（知识库总结等用户可见、需要「写后立即可读」的业务数据用）。
    监控类数据仍走 async_write；此处失败返回 False，调用方返回 503。"""
    try:
        conn = _get_conn()
        conn.execute(sql, params)
        conn.commit()
        return True
    except Exception as e:
        _logger.error(f"[Monitor DB Write Error] 同步写入失败: {str(e)[:120]} | SQL: {str(sql)[:100]}")
        return False


def sync_write_transaction(statements) -> bool:
    """事务性批量写入（同连接、同事务，一次 commit）。

    用于「多步写必须原子」的场景（如会话删除：先删知识库关联、再软删会话行）。
    statements: iterable of (sql, params)
    任一步失败整体回滚，返回 False，调用方返回 503/409。

    2026-11-29（新增-1）：改用 _get_conn() 的线程本地连接，不再每次新建。
    此前 sqlite3.connect(...) 裸建连绕过了 _get_conn() 的 busytimeout/WAL/
    synchronous=NORMAL/0600 权限设置；且 BEGIN EXCLUSIVE 会阻塞同库的所有读，
    会话删除这种轻量两步写用 IMMEDIATE 已足够（只在首次写时取 RESERVED 锁，
    与 WAL 的「读不阻塞写」正常协作）。

    注意：isolation_level 由 _get_conn() 建立时默认（""=隐式事务），故这里
    显式 BEGIN 后需显式 COMMIT/ROLLBACK——与下方 sync_write 的 conn.commit()
    走的是不同路径，两者互不嵌套。
    """
    conn = None
    try:
        conn = _get_conn()
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        for sql, params in statements:
            cur.execute(sql, params)
        conn.commit()
        return True
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        _logger.error(f"[Monitor DB Write Error] 事务写入失败: {str(e)[:120]}")
        return False


def checked_write(sql: str, params: tuple, label: str, tag: str = "Monitor") -> bool:
    """写队列满时打印告警的 async_write（P1-high：关键监控数据不静默丢失）。

    2026-10-06 复核：message_tracker / llm_tracer / cost_tracker 三个模块各持
    一份逐字相同的本地实现（仅打印前缀不同）——收敛到此处，tag 承载模块前缀。
    """
    ok = async_write(sql, params)
    if not ok:
        _logger.warning(f"[{tag}] 监控写入队列已满，{label} 丢失")
    return ok


# ===== 查询辅助 =====

def get_dropped_writes() -> int:
    """P3：写队列因满 / 写线程已关闭而丢弃的条数（累计）。

    此前这个计数器只进 stdout 日志，任何接口/指标都读不到 —— 「监控数据丢了」
    这个最关键的信号无法被监控。现由 MetricsExporter 暴露到 /metrics 与
    /api/snapshot。

    2026-10-13（P1-32）：删除「超阈值经 AlertManager 告警」这句未兑现的承诺——
    本模块不能反向依赖 alert_manager（会成环），实际出口是
    `_db_writer` 最终失败分支的累计日志（每 100 条一条醒目告警，见
    get_failed_writes 的计数）。两类丢弃分开计数，不再互相掩盖。
    """
    return _dropped_writes


def get_failed_writes() -> int:
    """2026-10-13（P1-32）：重试 3 次仍失败、最终丢弃的条数（累计）。

    此前这类丢弃只打印一行就没了，`get_dropped_writes()` 也恒为 0——「表结构缺列 /
    主键冲突 / 锁超时导致监控数据一直写不进去」这种故障没有任何可读信号。
    """
    return _failed_writes


def query(sql: str, params: tuple = ()) -> list[dict]:
    """同步查询（用于 Dashboard / 回放）"""
    conn = _get_conn()
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def shutdown(timeout: float = 10.0):
    """P0-7：优雅关闭 — 先等待队列排空（防回队项排在哨兵之后丢失），再置哨兵并 join。

    2026-10-06 待办闭环：哨兵入队加超时——原 `put()` 无超时，队列满（写线程
    已死/卡住）时在此**永久阻塞、进程关不掉**；现超时后放弃排空并如实告警。
    P0-4 修复：哨兵 put 超时后增加重试，写线程未排空时强制 flush 残留条目。
    """
    global _writer_stopped
    deadline = time.time() + timeout
    while _write_queue.qsize() > 0 and time.time() < deadline:
        time.sleep(0.1)
    # 2026-10-13（P1-31）：排空等待结束、送哨兵之前置位——此后 async_write 一律
    # 返回 False 并计入 _dropped_writes，不再出现「入队成功但没人消费」的静默丢失
    _writer_stopped = True
    _sentinel_ok = False
    # P0-4 修复：哨兵 put 增加重试（最多 3 次，每次间隔 0.5s）
    for _retry in range(3):
        try:
            _write_queue.put((None, None), timeout=max(0.5, deadline - time.time()))
            _sentinel_ok = True
            break
        except Exception:
            if _retry < 2:
                time.sleep(0.5)
            continue
    if not _sentinel_ok:
        _logger.warning("[Monitor DB] 关闭哨兵入队超时（队列满/写线程已停），跳过优雅排空")
    if _sentinel_ok:
        _writer_thread.join(timeout=max(2.0, deadline - time.time()))
        if _writer_thread.is_alive():
            _logger.warning("[Monitor DB] 写线程未排空，强制 flush 残留条目")
            # P0-4 修复：写线程未结束时，尝试从队列中取出残留条目并同步写入
            try:
                while not _write_queue.empty():
                    item = _write_queue.get_nowait()
                    if item and item[0] is not None:
                        sync_write(item[0], item[1])
            except Exception:
                pass
    # 关闭线程本地连接
    conn = getattr(_conn_local, "conn", None)
    if conn:
        try:
            conn.close()
        except Exception:
            pass
        _conn_local.conn = None


# ═══ 已删除会话 30 天物理清理 ═══
_CLEANUP_INTERVAL_SECONDS = 24 * 3600       # 每天检查一次
_DELETED_RETENTION_SECONDS = 30 * 24 * 3600  # 30 天保留期
_UPLOAD_DIR = Path(os.environ["UPLOAD_DIR"]) if os.environ.get("UPLOAD_DIR") \
    else Path(__file__).parent.parent / "uploads"  # P2-5：测试隔离（同 state.UPLOAD_DIR）


def _cleanup_deleted_sessions() -> int:
    """物理清理 deleted_at 超过 30 天的会话及其关联数据，返回清理会话数。

    2026-10-06 复核：关联表清理改「一表一条 IN 语句」批量执行——此前逐会话逐表
    DELETE（N 会话 × 18 语句、N 个事务）。批量后语句数与会话数解耦；磁盘目录
    仍按会话逐个删（失败互不影响）。批量事务失败整体回滚、下一轮重试（均为
    纯按键删除，失败面极小）。
    """
    cutoff = time.time() - _DELETED_RETENTION_SECONDS
    try:
        conn = _get_conn()
        rows = conn.execute(
            "SELECT id FROM sessions WHERE status='deleted' AND deleted_at <= ?",
            (cutoff,)
        ).fetchall()
        if not rows:
            return 0
        sids = [r["id"] for r in rows]
        ph = ",".join("?" * len(sids))
        try:
            with conn:
                # 关联监控/业务表（外键未启用级联，手动清理）——按表批量
                # High-1 修复：表名白名单映射，杜绝 f-string 注入可能
                _CLEANUP_TABLE_MAP = {
                    "messages": "messages",
                    "speaker_stats": "speaker_stats",
                    "speaker_selection": "speaker_selection",
                    "topic_log": "topic_log",
                    "llm_traces": "llm_traces",
                    "safety_log": "safety_log",
                    "anomaly_log": "anomaly_log",
                    "token_usage": "token_usage",
                    "agent_health": "agent_health",
                    "task_items": "task_items",
                    "session_files": "session_files",
                    "session_todos": "session_todos",
                    "session_skills": "session_skills",
                    "session_strategies": "session_strategies",
                    "kb_summaries": "kb_summaries",
                    "audit_log": "audit_log",
                    "sessions": "sessions",
                }
                for tbl in ("messages", "speaker_stats", "speaker_selection", "topic_log",
                            "llm_traces", "safety_log", "anomaly_log", "token_usage",
                            "agent_health", "task_items", "session_files",
                            "session_todos", "session_skills", "session_strategies"):
                    if tbl not in _CLEANUP_TABLE_MAP:
                        raise ValueError(f"非法表名: {tbl}")
                    conn.execute("DELETE FROM {} WHERE session_id IN ({})".format(tbl, ph), sids)
                # kb_summaries 双口径：单列 session_id + session_ids JSON 数组
                if "kb_summaries" not in _CLEANUP_TABLE_MAP:
                    raise ValueError("非法表名: kb_summaries")
                conn.execute("DELETE FROM {} WHERE session_id IN ({})".format("kb_summaries", ph), sids)
                for sid in sids:
                    conn.execute("DELETE FROM kb_summaries WHERE session_ids LIKE ?",
                                 (f'%"{sid}"%',))
                if "audit_log" not in _CLEANUP_TABLE_MAP:
                    raise ValueError("非法表名: audit_log")
                conn.execute("DELETE FROM {} WHERE target IN ({})".format("audit_log", ph), sids)
                if "sessions" not in _CLEANUP_TABLE_MAP:
                    raise ValueError("非法表名: sessions")
                conn.execute("DELETE FROM {} WHERE id IN ({})".format("sessions", ph), sids)
        except Exception as e:
            _logger.warning(f"[Cleanup] 批量清理失败（整批回滚，下轮重试）: {e}")
            return 0
        cleaned = 0
        for sid in sids:
            # 磁盘文件
            try:
                import shutil
                shutil.rmtree(_UPLOAD_DIR / sid, ignore_errors=True)
            except Exception:
                pass
            cleaned += 1
        _logger.warning(f"[Cleanup] 已清理 {cleaned} 个超过 30 天的已删除会话")
        return cleaned
    except Exception as e:
        _logger.warning(f"[Cleanup] 清理任务失败: {e}")
        return 0


def _cleanup_loop():
    """后台守护线程：启动时立即执行一次清理，之后按分钟节拍巡检 + 每天清理一次。

    2026-10-13（P1-35）：节拍从「睡 24h」改为「睡 60s」——顺带承担
    `monitor.watchdog.run_periodic_checks()` 的失联 / ERROR_SPIKE 巡检
    （这两条告警链路此前全仓无调用方）。会话清理仍按 _CLEANUP_INTERVAL_SECONDS
    计时触发，语义不变。
    """
    last_cleanup = 0.0   # 0 → 首圈立即清理（与原「启动时执行一次」一致）
    while True:
        now = time.time()
        if now - last_cleanup >= _CLEANUP_INTERVAL_SECONDS:
            last_cleanup = now
            try:
                _cleanup_deleted_sessions()
            except Exception as e:
                _logger.warning(f"[Cleanup] 定时清理失败: {e}")
        # 2026-10-13（P1-35）：函数内 import（db ← watchdog ← health_checker 会成环）；
        # 巡检自身不抛异常，这里再兜一层——本线程还挂着会话清理，绝不能死
        try:
            from .watchdog import run_periodic_checks
            run_periodic_checks()
        except Exception as e:
            _logger.warning(f"[Cleanup] ⚠️ 周期巡检异常（已忽略，下轮重试）: {str(e)[:120]}")
        time.sleep(60)


def start_cleanup_scheduler():
    """启动已删除会话物理清理后台线程（幂得：重复调用只启动一次）。"""
    if getattr(start_cleanup_scheduler, "_started", False):
        return
    start_cleanup_scheduler._started = True
    t = threading.Thread(target=_cleanup_loop, daemon=True, name="deleted-session-cleanup")
    t.start()
    _logger.warning("[Cleanup] 已删除会话 30 天清理调度器已启动")
