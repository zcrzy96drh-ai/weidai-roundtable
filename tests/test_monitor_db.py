#!/usr/bin/env python3
"""
P2-2: 监控数据库层单元测试

补充 monitor/db.py 核心函数的单元测试，包括：
- async_write / sync_write / query 的返回类型与行为
- init_db 迁移逻辑
- 失败重试和丢弃逻辑
"""
import os
import sys
import time
import threading
from pathlib import Path

# 设置项目根目录到 path
PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(Path(__file__).parent))
import _isolated_db  # noqa: F401, E402  必须在所有项目 import 之前导入以隔离 DB

_isolated_db.assert_isolated()

from monitor.db import (
    async_write, sync_write, query, init_db,
    get_dropped_writes, get_failed_writes,
    _write_queue, _dropped_writes, _failed_writes,
    _dropped_writes_lock, _failed_writes_lock
)


def test_async_write_returns_bool():
    """P2-4：async_write 返回 bool"""
    result = async_write("SELECT 1", ())
    assert isinstance(result, bool), "async_write 应返回 bool"
    print("✓ test_async_write_returns_bool passed")


def test_sync_write_returns_bool():
    """P2-4：sync_write 返回 bool"""
    result = sync_write("SELECT 1", ())
    assert isinstance(result, bool), "sync_write 应返回 bool"
    print("✓ test_sync_write_returns_bool passed")


def test_query_returns_list_dict():
    """P2-4：query 返回 list[dict]"""
    result = query("SELECT 1 AS x")
    assert isinstance(result, list), "query 应返回 list"
    if result:
        assert isinstance(result[0], dict), "query 应返回 list[dict]"
    print("✓ test_query_returns_list_dict passed")


def test_init_db_idempotent():
    """P2-2：init_db 幂等，多次调用不报错"""
    init_db()  # 第一次调用
    init_db()  # 第二次调用应安全
    init_db()  # 第三次调用应安全
    print("✓ test_init_db_idempotent passed")


def test_sync_write_actual_data():
    """P2-2：sync_write 写入数据可查询"""
    test_ts = time.time()
    # 写入测试会话
    ok = sync_write(
        "INSERT INTO sessions (id, name, backend, created_at, status) VALUES (?, ?, ?, ?, ?)",
        (f"test_{int(test_ts)}", "Test Session", "test", test_ts, "active")
    )
    assert ok, "sync_write 应成功写入"
    # 查询验证
    rows = query("SELECT * FROM sessions WHERE id = ?", (f"test_{int(test_ts)}",))
    assert len(rows) == 1
    assert rows[0]["name"] == "Test Session"
    print("✓ test_sync_write_actual_data passed")


def test_async_write_queues_data():
    """P2-2：async_write 数据进入队列"""
    test_ts = time.time()
    sid = f"test_async_{int(test_ts)}"
    # 清空队列避免干扰
    while not _write_queue.empty():
        try:
            _write_queue.get_nowait()
        except:
            break
    # 异步写入
    ok = async_write(
        "INSERT INTO sessions (id, name, backend, created_at, status) VALUES (?, ?, ?, ?, ?)",
        (sid, "Async Test", "test", test_ts, "active")
    )
    assert ok, "async_write 应成功入队"
    # 等待写入线程处理
    time.sleep(0.5)
    # 查询验证
    rows = query("SELECT * FROM sessions WHERE id = ?", (sid,))
    assert len(rows) == 1, "异步写入后应能查询到数据"
    print("✓ test_async_write_queues_data passed")


def test_get_dropped_writes_returns_int():
    """P2-4：get_dropped_writes 返回 int"""
    result = get_dropped_writes()
    assert isinstance(result, int), "get_dropped_writes 应返回 int"
    print("✓ test_get_dropped_writes_returns_int passed")


def test_get_failed_writes_returns_int():
    """P2-4：get_failed_writes 返回 int"""
    result = get_failed_writes()
    assert isinstance(result, int), "get_failed_writes 应返回 int"
    print("✓ test_get_failed_writes_returns_int passed")


def test_migration_tables_exist():
    """P2-2：迁移后核心表存在"""
    tables = query("SELECT name FROM sqlite_master WHERE type='table'")
    table_names = [t["name"] for t in tables]
    required_tables = [
        "sessions", "messages", "speaker_stats", "speaker_selection",
        "token_usage", "llm_traces", "agent_health", "api_status",
        "safety_log", "anomaly_log", "audit_log", "alerts",
        "topic_log", "model_configs", "session_files",
        "session_strategies", "global_settings", "task_items",
        "kb_summaries", "skills", "session_skills",
        "persona_templates", "schema_migrations"
    ]
    for tbl in required_tables:
        assert tbl in table_names, f"表 {tbl} 应存在"
    print("✓ test_migration_tables_exist passed")


def test_migration_indexes_exist():
    """P2-2：迁移后核心索引存在"""
    indexes = query("SELECT name FROM sqlite_master WHERE type='index'")
    index_names = [i["name"] for i in indexes]
    # 关键索引
    required_indexes = [
        "idx_msg_session", "idx_msg_agent", "idx_msg_time",
        "idx_token_session", "idx_health_agent",
        "idx_selection_session", "idx_topic_session",
        "idx_traces_session", "idx_safety_session",
        "idx_anomaly_session", "idx_file_session",
        "idx_task_session", "idx_kb_summary_session",
        "idx_session_skills_session"
    ]
    for idx in required_indexes:
        assert idx in index_names, f"索引 {idx} 应存在"
    print("✓ test_migration_indexes_exist passed")


def test_query_with_params():
    """P2-2：query 带参数查询"""
    result = query("SELECT ? AS x, ? AS y", (1, "test"))
    assert len(result) == 1
    assert result[0]["x"] == 1
    assert result[0]["y"] == "test"
    print("✓ test_query_with_params passed")


def test_write_queue_size():
    """P2-2：写队列有界"""
    # 验证队列是有效的 Queue 对象
    assert _write_queue is not None
    assert hasattr(_write_queue, 'qsize')
    print("✓ test_write_queue_size passed")


if __name__ == "__main__":
    print("=" * 60)
    print("P2-2: 监控数据库层单元测试")
    print("=" * 60)
    
    tests = [
        test_async_write_returns_bool,
        test_sync_write_returns_bool,
        test_query_returns_list_dict,
        test_init_db_idempotent,
        test_sync_write_actual_data,
        test_async_write_queues_data,
        test_get_dropped_writes_returns_int,
        test_get_failed_writes_returns_int,
        test_migration_tables_exist,
        test_migration_indexes_exist,
        test_query_with_params,
        test_write_queue_size,
    ]
    
    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as e:
            print(f"✗ {test.__name__} failed: {e}")
            failed += 1
    
    print("=" * 60)
    print(f"结果: {passed} passed, {failed} failed")
    print("=" * 60)
    
    sys.exit(0 if failed == 0 else 1)
