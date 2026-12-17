#!/usr/bin/env python3
"""
知识库功能测试 — 页面 / 会话列表 / 关键词搜索 / 勾选组合总结 / 导出 / 客户端显示选项

LLM 调用打桩点 = knowledge._call_summarize_llm 模块级全局名（与冒烟测试
替换 chat_mod.run_groupchat 同款惯例），其余全部走真实路由与真实落库：
搜索命中 → 勾选组合总结（持久化/顺序无关/组合锁 409/空勾选 404/不存在 404）
→ 导出（md/docx/坏格式 400）→ 余额不足 402 失败落库 → 删除会话联动清理
→ 单会话总结端点已移除 → 客户端显示选项（开放读 + 后台改）。
运行: venv/bin/python3 tests/test_knowledge.py
"""
import sys
import time
import uuid
from pathlib import Path

PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(Path(__file__).parent))

import _isolated_db  # noqa: F401  清单 1.8：隔离必须在一切项目 import 之前生效

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  ✅ {name}")
    else:
        FAILED.append(name)
        print(f"  ❌ {name}  {detail}")
        raise AssertionError(f"{name}  {detail}")


STUB_TEXT = "测试知识库总结：讨论了 X 与 Y。"


def _fake_llm(messages, max_tokens=0):
    return STUB_TEXT, "test-model", 10, 20


def test_knowledge():
    import server as srv
    from fastapi.testclient import TestClient
    import knowledge as kb
    from monitor.db import sync_write

    # 回归守卫：本文件必须跑在临时库上（见 _isolated_db）。
    # 没有这条，隔离块被删掉也不会有人发现——直到生产库里又冒出测试残留行。
    _isolated_db.assert_isolated()
    from monitor.db import DB_PATH as _DB_PATH
    check("测试库已隔离（不写生产 monitor_data.db）",
          "cap_test_db_" in str(_DB_PATH), f"实际 DB_PATH={_DB_PATH}")

    client = TestClient(srv.app, client=("127.0.0.1", 51234))  # 2026-10-06：模拟回环来源
    headers = {"X-Admin-Token": srv.ADMIN_TOKEN} if srv.ADMIN_AUTH_ENABLED else {}
    sid = uuid.uuid4().hex[:16]

    orig_call = kb._call_summarize_llm
    call_count = {"n": 0}

    def counting_fake(messages, max_tokens=0):
        call_count["n"] += 1
        return _fake_llm(messages, max_tokens)

    kb._call_summarize_llm = counting_fake

    try:
        # 1. 页面与基础端点
        r = client.get("/kb")
        check("GET /kb 页面 → 200", r.status_code == 200, f"got {r.status_code}")

        # 1b. 清单 1.11：知识库端点挂「本机或管理员」守卫
        # 2026-10-06：主 client 已模拟**回环**来源（无令牌环境也能走本机信任路径）；
        # 非回环 401 用例改用默认 TestClient（client="testclient"，即非回环）单独构造。
        _nonlocal = TestClient(srv.app)
        if srv.ADMIN_AUTH_ENABLED:
            r = _nonlocal.get("/api/knowledge/sessions")
            check("非本机无令牌 GET /api/knowledge/sessions → 401（本机或管理员守卫）",
                  r.status_code == 401, f"got {r.status_code}")
            r = client.get("/api/knowledge/search?q=xx", headers=headers)
            check("带管理员令牌 → 200", r.status_code == 200, f"got {r.status_code}")
        else:
            # 未配令牌：回环来源应被本机信任放行（此前该路径从未被测试覆盖）
            r = client.get("/api/knowledge/sessions")
            check("本机来源无令牌 → 200（本机信任路径）", r.status_code == 200,
                  f"got {r.status_code}")

        r = client.get("/api/knowledge/sessions", headers=headers)
        check("GET /api/knowledge/sessions → 200 且含 sessions",
              r.status_code == 200 and "sessions" in r.json(), f"got {r.status_code}")

        # 2. 单会话总结端点已移除
        r = client.get("/api/knowledge/sessions/ffffffffffffffff/summary")
        check("单会话总结 GET 已移除 → 404", r.status_code == 404, f"got {r.status_code}")
        r = client.post("/api/knowledge/sessions/ffffffffffffffff/summarize")
        check("单会话总结 POST 已移除 → 404", r.status_code == 404, f"got {r.status_code}")

        # 3. 建真实会话并直插两条消息（一条含关键词「大桥」）
        r = client.post("/api/sessions", headers=headers, json={"name": "知识库测试会话"})
        check("POST /api/sessions → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        sid = r.json().get("session_id", sid)
        now = time.time()
        for i, (agent, content) in enumerate([
                ("deepseek", "我们讨论跨江大桥的建设方案"),
                ("qwen", "今天的讨论到此结束")]):
            ok = sync_write(
                """INSERT INTO messages
                   (id, session_id, agent_name, role, content, content_length,
                    timestamp, round_num, input_tokens, output_tokens, is_pruned)
                   VALUES (?,?,?,?,?,?,?,?,?,?,0)""",
                (uuid.uuid4().hex[:12], sid, agent, "assistant", content,
                 len(content), now + i, 1, 5, 5))
            check(f"直插消息 {i+1} 落库", ok, "sync_write 返回 False")

        # 4. 搜索
        r = client.get("/api/knowledge/search?q=大桥", headers=headers)
        body = r.json() if r.status_code == 200 else {}
        hits = [x for x in body.get("results", []) if x["session_id"] == sid]
        check("GET /api/knowledge/search?q=大桥 → 200 且命中",
              r.status_code == 200 and len(hits) == 1, f"got {r.status_code}: {r.text[:120]}")
        check("match_count == 1 且 snippet 含关键词",
              hits and hits[0]["match_count"] == 1 and "大桥" in (hits[0].get("snippet") or ""),
              f"hits={hits}")
        r = client.get("/api/knowledge/search?q=", headers=headers)
        check("空关键词搜索 → 400", r.status_code == 400, f"got {r.status_code}")

        # 5. 勾选组合总结（打桩）→ 落库；顺序无关
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid]})
        body = r.json() if r.status_code == 200 else {}
        check("POST summarize-selected → 200 且 done",
              r.status_code == 200 and body.get("status") == "done"
              and body.get("summary") == STUB_TEXT, f"got {r.status_code}: {r.text[:120]}")
        r = client.get(f"/api/knowledge/selection-summary?ids={sid}", headers=headers)
        body = r.json()
        check("GET selection-summary → done（持久化）",
              body.get("status") == "done" and body.get("summary") == STUB_TEXT, f"body={body}")
        r = client.get(f"/api/knowledge/selection-summary?ids={sid},ffffffffffffffff", headers=headers)
        body = r.json()
        check("勾选含无效 id 时按有效子集查回同一组合",
              body.get("status") == "done" and body.get("summary") == STUB_TEXT, f"body={body}")
        n_after_first = call_count["n"]
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid]})
        check("同组合再次 POST 默认幂等（不再重复烧 LLM，P3-10）",
              r.status_code == 200 and r.json().get("summary") == STUB_TEXT
              and call_count["n"] == n_after_first,
              f"got {r.status_code}, calls={call_count['n']}")
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid], "force": True})
        check("force=True 显式重新生成（桩调用 +1）",
              r.status_code == 200 and call_count["n"] == n_after_first + 1,
              f"got {r.status_code}, calls={call_count['n']}")

        # 第十一轮：本段新增了 2 个 POST，清一次限流桶（5 次/分钟）避免后段用例撞 429
        import routers.knowledge as _rk
        _rk._KB_RATE_LIMIT.clear()

        # 6. 组合锁：生成中重复点击 → 409
        key = kb.selection_key([sid])
        assert kb.acquire_kb_lock(key), "测试侧抢占组合锁失败"
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid]})
        check("组合锁被占时 POST → 409", r.status_code == 409, f"got {r.status_code}: {r.text[:120]}")
        kb.release_kb_lock(key)
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid]})
        check("释放组合锁后 POST → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

        # 7. 空勾选 / 不存在会话 → 404
        r = client.post("/api/knowledge/summarize-selected", headers=headers, json={"session_ids": []})
        check("空勾选 POST → 404 中文提示",
              r.status_code == 404 and "会话" in r.json().get("detail", ""),
              f"got {r.status_code}: {r.text[:120]}")
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": ["ffffffffffffffff"]})
        check("勾选不存在的会话 → 404", r.status_code == 404, f"got {r.status_code}: {r.text[:120]}")

        # 8. 导出
        r = client.get("/api/knowledge/export?fmt=md", headers=headers)
        check("导出全部 md → 200 且含总结文本",
              r.status_code == 200 and STUB_TEXT in r.text, f"got {r.status_code}")
        check("md 导出响应头为附件",
              "attachment" in r.headers.get("content-disposition", ""),
              f"cd={r.headers.get('content-disposition')}")
        r = client.get(f"/api/knowledge/export?fmt=md&ids={sid}", headers=headers)
        check("导出指定组合 md → 200", r.status_code == 200 and STUB_TEXT in r.text,
              f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/knowledge/export?fmt=docx", headers=headers)
        check("导出全部 docx → 200 且为 Word 类型",
              r.status_code == 200 and "wordprocessingml" in r.headers.get("content-type", ""),
              f"got {r.status_code}: {r.headers.get('content-type')}")
        r = client.get("/api/knowledge/export?fmt=pdf", headers=headers)
        check("坏格式导出 → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.get("/api/knowledge/export?fmt=md&ids=ffffffffffffffff", headers=headers)
        check("导出无总结的组合 → 404", r.status_code == 404, f"got {r.status_code}")

        # 9. 余额不足失败路径 → 402 + failed 落库
        def balance_fail(messages, max_tokens=0):
            raise kb.KnowledgeError("LLM_402_BALANCE", "余额不足")
        kb._call_summarize_llm = balance_fail
        r = client.post("/api/knowledge/summarize-selected", headers=headers,
                          json={"session_ids": [sid], "force": True})  # 第十一轮：force 才真重跑（同组合已有 done）
        check("余额不足 POST → 402 中文提示",
              r.status_code == 402 and "余额不足" in r.json().get("detail", ""),
              f"got {r.status_code}: {r.text[:120]}")
        r = client.get(f"/api/knowledge/selection-summary?ids={sid}", headers=headers)
        body = r.json()
        check("失败落库：GET → failed 且 error_code 正确",
              body.get("status") == "failed" and body.get("error_code") == "LLM_402_BALANCE",
              f"body={body}")

        # 10. 客户端显示选项（开放读 + 后台改）
        r = client.get("/api/client-display")
        opts = r.json().get("options", {}) if r.status_code == 200 else {}
        check("GET /api/client-display → 200 且默认：消耗/策略/发言决策/告警隐藏",
              r.status_code == 200 and opts.get("当前消耗") is False
              and opts.get("协作策略") is False and opts.get("发言决策") is False
              and opts.get("告警") is False,
              f"got {r.status_code}: {r.text[:120]}")
        check("默认：参与模型/任务看板显示",
              opts.get("参与模型") is True and opts.get("任务看板") is True, f"opts={opts}")
        # 逐轮累加：批次六「Skill 上传」（默认关，入口类）· N23「待办生成」（默认关，**行为类**）
        # · 用户指定新增「导出」与知识库三项（默认均开，纯显隐零成本）
        # · 2026-10-02 用户反馈「视角差异分歧」（默认关，行为类：改主持人总结提示词）
        # · 2026-10-03 用户要求删除「质检」全套（选项随之减一）
        check("选项共 13 项（含 Skill 上传 / 待办生成 / 视角差异分歧 / 导出 / 知识库三项）",
              len(opts) == 13, f"opts={opts}")
        check("待办生成默认关（行为开关：开着=每场讨论结束自动多跑一次 LLM）",
              opts.get("待办生成") is False, f"opts={opts}")
        check("视角差异分歧默认关（行为开关：开启后总结区分事实分歧/视角侧重点差异）",
              opts.get("视角差异分歧") is False, f"opts={opts}")
        check("新增入口默认开：导出 / 知识库三项",
              all(opts.get(k) is True for k in
                  ("导出", "知识库入口", "知识库上下文", "知识库导出")), f"opts={opts}")
        check("Skill 上传入口默认关（终端用户只能用后台预置的 Skill）",
              opts.get("Skill 上传") is False, f"opts={opts}")
        r = client.put("/api/admin/client-display", headers=headers,
                       json={"options": {"当前消耗": True, "告警": True, "未知项": True}})
        body = r.json() if r.status_code == 200 else {}
        saved = body.get("options", {})
        check("PUT /api/admin/client-display → 200（未知键忽略，其余保持）",
              r.status_code == 200 and saved.get("当前消耗") is True
              and saved.get("告警") is True and saved.get("协作策略") is False
              and "未知项" not in saved, f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/client-display")
        check("修改后开放读回显 → 告警 True",
              r.json().get("options", {}).get("告警") is True, f"body={r.text[:120]}")

        # 11. 删除会话 → 勾选组合总结联动清理
        r = client.delete(f"/api/sessions/{sid}", headers=headers)
        check("DELETE /api/sessions/{sid} → 200", r.status_code == 200, f"got {r.status_code}")
        rows = kb.query(
            "SELECT COUNT(*) as c FROM kb_summaries WHERE scope='selection' AND session_ids LIKE ?",
            (f'%"{sid}"%',))
        check("含该会话的勾选组合总结已联动清理", rows and rows[0]["c"] == 0, f"rows={rows}")

    finally:
        kb._call_summarize_llm = orig_call
        # 兜底清理（测试数据不留痕）
        try:
            client.delete(f"/api/sessions/{sid}", headers=headers)
        except Exception:
            pass
        from monitor.db import sync_write as _sw
        # 只清理测试生成的组合总结，避免误删用户数据
        _sw("DELETE FROM kb_summaries WHERE scope='selection' AND session_ids LIKE ?",
            (f'%{sid}%',))
        # 恢复客户端显示选项默认值（测试改动了它）
        _sw("DELETE FROM global_settings WHERE key='client_display_options'")
        # 确保测试残留的锁全部释放
        for k in list(kb._kb_locks.keys()):
            if kb._kb_locks[k].locked():
                kb._kb_locks[k].release()


if __name__ == "__main__":
    test_knowledge()
    print("\n" + "=" * 56)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项:", FAILED)
        sys.exit(1)
    print("全部通过 🎉")
