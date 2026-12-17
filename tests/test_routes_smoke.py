#!/usr/bin/env python3
"""
路由级冒烟测试 — 覆盖全部核心 HTTP 路径，防止重构拆分后漏 import 导致
"纯函数测试全过但平台不可运行"再次发生（审计复核第一批的完成标准）。

run_groupchat 以 stub 替换（真实群聊需真实 LLM API），其余全部走真实路由代码：
建会话 → chat 启动 → SSE 推流 → 插话 → 暂停/恢复 → 停止 → 上传 → 消息列表 →
任务看板 → 删除会话 → 静态资源 → 管理列表 → 快照/指标。
运行: venv/bin/python3 tests/test_routes_smoke.py
"""
import asyncio
import os
import sys
import uuid
from pathlib import Path

PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(Path(__file__).parent))

# 技术债（清单 §四 / 1.8）：测试必须跑在进程级临时库上（MONITOR_DB_PATH），从根上
# 隔离生产 monitor_data.db——必须在 import server 之前生效（init_db 会打开库）。
# 守卫断言在 test_routes_smoke() 开头（隔离块被删掉立即失败）。
import _isolated_db  # noqa: F401

# 固定测试管理令牌：使「带 X-Admin-Token」的 admin_token_valid 校验能通过。
# auth 在 import server 时读取 ADMIN_TOKEN 环境变量；未配置 .env 时本测试环境的
# headers 恒为空，导致「带令牌」类用例实际变成「带空令牌」。只影响本测试进程。
os.environ.setdefault('ADMIN_TOKEN', 'test-admin-token')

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


def _smoke_run_groupchat(stub_frames):
    """生成 run_groupchat stub：推送状态帧并维护 session_status"""
    async def fake(sid, message, active_models, moderator, max_rounds, mode="normal",
                   strategy=None, include_history=True):
        import server as srv
        srv.session_status[sid] = "running"
        for event, data in stub_frames(sid, message, active_models, moderator):
            srv.push_sse(sid, event, data)
        srv.session_status[sid] = "idle"
    return fake


def _default_frames(sid, message, active_models, moderator):
    return [
        ("status", {"status": "started", "message": message,
                    "models": active_models, "skipped": {}, "moderator": moderator,
                    "system_message": "冒烟测试系统消息"}),
        ("agent_message", {"id": "smoke" + sid[:4], "speaker": "deepseek",
                           "display_name": "🔷 deepseek", "content": "冒烟测试发言",
                           "round": 1, "tokens": 10, "backend": "deepseek",
                           "backend_icon": "🔷", "backend_color": "#4B6BFB",
                           "side": "", "time": "12:00:00"}),
        ("done", {"status": "completed", "messages_count": 1, "total_tokens": 10,
                  "rounds": 1, "models_participated": active_models,
                  "moderator": moderator, "moderator_anonymous": True,
                  "ended_by": "discussion_ended"}),
    ]


def test_routes_smoke():
    import server as srv
    from fastapi.testclient import TestClient
    import routers.chat as chat_mod

    # 回归守卫：本文件必须跑在临时库上（见文件头 _isolated_db 说明）。
    # 没有这条，隔离块被删掉也不会有人发现——直到生产库里又冒出测试残留行。
    _isolated_db.assert_isolated()
    from monitor.db import DB_PATH as _DB_PATH
    check("测试库已隔离（不写生产 monitor_data.db）",
          "cap_test_db_" in str(_DB_PATH), f"实际 DB_PATH={_DB_PATH}")

    # 2026-10-06 审查修复：client=回环——TestClient 默认来源是 "testclient"，
    # 无 ADMIN_TOKEN 环境（CI/裸机）下走不进「本机信任」分支，整文件必失败。
    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    headers = {"X-Admin-Token": srv.ADMIN_TOKEN} if srv.ADMIN_AUTH_ENABLED else {}
    sid = uuid.uuid4().hex[:16]

    # 安装 run_groupchat stub（chat 模块全局名）
    orig_run = chat_mod.run_groupchat
    chat_mod.run_groupchat = _smoke_run_groupchat(_default_frames)

    try:
        # 0. 会话列表开放只读（完整版审计 P0-1/P0-2：无令牌也应可用，
        # 否则配置 ADMIN_TOKEN 后首页侧栏为空、dashboard 401）
        r = client.get("/api/sessions")
        check("无令牌 GET /api/sessions → 200（公开只读）", r.status_code == 200, f"got {r.status_code}")

        # 1. 建会话（POST /api/sessions → 走真实 MonitoredSession 落库）
        r = client.post("/api/sessions", headers=headers,
                        json={"name": "冒烟测试会话",
                              "active_models": ["deepseek", "qwen"],
                              "moderator": "deepseek"})
        check("POST /api/sessions → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        sid = r.json().get("session_id", sid)

        # 2. chat 启动（真实路由：状态置位 + create_task）
        # 注：create_task 的 stub 在 TestClient 请求事件循环关闭后不会执行，
        # 帧由下方手动 push_sse 提供（stream 路由的真实序列化/重放路径完整覆盖）
        r = client.post(f"/api/chat/{sid}", json={"message": "冒烟测试提问",
                                                  "active_models": ["deepseek", "qwen"],
                                                  "moderator": "deepseek", "max_rounds": 3,
                                                  "mode": "normal"})
        check("POST /api/chat/{sid} → processing", r.status_code == 200
              and r.json().get("status") == "processing", f"got {r.status_code}: {r.text[:120]}")

        # 3. SSE 推流：手动推帧进环形缓冲 → 直接驱动 stream 端点的 async 生成器
        #（HTTP 层 iter_lines 会阻塞在服务端 120s heartbeat 上，故绕开连接层，
        #   用 wait_for 超时控制逐帧读取——json.dumps/重放/订阅路径完整覆盖）
        srv.session_status[sid] = "running"
        for event, data in _default_frames(sid, "冒烟测试提问", ["deepseek", "qwen"], "deepseek"):
            srv.push_sse(sid, event, data)

        async def _collect_sse(sid, limit=6, timeout=2.0):
            import routers.chat as chat_mod
            class _Req:
                headers = {}
            resp = await chat_mod.stream(sid, _Req(), 0)
            frames = []
            it = resp.body_iterator
            try:
                for _ in range(limit):
                    try:
                        chunk = await asyncio.wait_for(it.__anext__(), timeout)
                    except (asyncio.TimeoutError, StopAsyncIteration):
                        break
                    frames.append(chunk)
            finally:
                try:
                    await it.aclose()
                except Exception:
                    pass
            return frames

        frames = asyncio.run(_collect_sse(sid))
        check("SSE 帧可达（含 done）", any('"event": "done"' in f for f in frames), f"frames={len(frames)}")
        r = client.post(f"/api/chat/{sid}/interject", json={"message": "插话测试"})
        check("POST /api/chat/{sid}/interject → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

        # 4b. N9/N20：引用追问 / 定向追问（服务端组合文案，队列仍是字符串）
        from chat_engine import speaker_alias
        from state import (session_messages as _sm, session_interj as _si,
                           session_mention_queue as _smq)
        # 通用化后空库 identities 只含 moderator；seed moonshot→Kimi 让 N9 别名可反解
        import monitor.db as _mdb_n9
        from engine.identities import invalidate_identities_cache as _inv_ids_n9
        _mdb_n9.sync_write("INSERT OR REPLACE INTO model_configs (id, display_name) VALUES (?,?)",
                           ("moonshot", "Kimi"))
        _inv_ids_n9()   # 身份缓存 5s TTL：不过期会让新模型映射不到
        alias_kimi = speaker_alias(sid, "moonshot")
        _orig_msgs = list(_sm.get(sid, []))
        _sm[sid] = [{"id": "m_ref_1", "speaker": alias_kimi, "round": 3,
                     "content": "我认为成本估算偏乐观【任务-1-完成】，应按 3 倍冗余算"}]
        while not _si[sid].empty():          # 清掉上一条插话，便于断言本次入队内容
            _si[sid].get_nowait()
        _smq[sid] = []

        r = client.post(f"/api/chat/{sid}/interject",
                        json={"message": "这条的依据是什么？", "ref_mid": "m_ref_1"})
        check("N9 引用追问 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        n9 = _si[sid].get_nowait()
        check("N9 组合引用块 + 保留用户追问语",
              n9.startswith("> @Kimi（第 3 轮）：") and "这条的依据是什么？" in n9, repr(n9))
        check("N9 引用摘要剔除协议串", "【任务-1-完成】" not in n9, repr(n9))
        check("N9 @点名解析到显示名", n9.rstrip().endswith("@Kimi 这条的依据是什么？"), repr(n9))
        check("N9 预置 @提及队列（被追问者下一位发言）", _smq[sid] == ["moonshot"], repr(_smq[sid]))

        r = client.post(f"/api/chat/{sid}/interject",
                        json={"message": "请展开说说", "target": "moonshot"})
        check("N20 定向追问 → 200", r.status_code == 200, f"got {r.status_code}")
        n20 = _si[sid].get_nowait()
        check("N20 无引用块、仅 @点名", n20 == "@Kimi 请展开说说", repr(n20))

        r = client.post(f"/api/chat/{sid}/interject",
                        json={"message": "x", "ref_mid": "不存在的消息id"})
        check("N9 引用不存在的消息 → 404", r.status_code == 404, f"got {r.status_code}")

        r = client.post(f"/api/chat/{sid}/interject", json={"message": "普通插话"})
        check("旧插话行为不变（纯文本入队，不组合）",
              r.status_code == 200 and _si[sid].get_nowait() == "普通插话")
        _sm[sid] = _orig_msgs                  # 还原，避免影响后续断言

        # 4c. N10：会话重命名 / 置顶（运行中同样可改，只动元数据）
        r = client.patch(f"/api/sessions/{sid}", json={"name": "跨江大桥·处置推演"})
        check("PATCH 重命名 → 200 且回吐新名",
              r.status_code == 200 and r.json().get("name") == "跨江大桥·处置推演",
              f"got {r.status_code}: {r.text[:120]}")
        r = client.patch(f"/api/sessions/{sid}", json={"name": "  多   空  格  "})
        check("PATCH 重命名折叠空白", r.json().get("name") == "多 空 格", r.text[:120])
        r = client.patch(f"/api/sessions/{sid}", json={"pinned": True})
        check("PATCH 置顶 → 200", r.status_code == 200 and r.json().get("pinned") == 1,
              f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/sessions")
        row = next((x for x in r.json() if x.get("id") == sid), None)
        check("列表回读：name/pinned 已落库",
              bool(row) and row.get("name") == "多 空 格" and row.get("pinned") == 1, str(row))
        check("置顶会话排在列表最前", bool(r.json()) and r.json()[0].get("id") == sid,
              f"首项={r.json()[0].get('id') if r.json() else None}")
        r = client.patch(f"/api/sessions/{sid}", json={})
        check("PATCH 空 body → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.patch(f"/api/sessions/{sid}", json={"name": "   "})
        check("PATCH 纯空白名 → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.patch(f"/api/sessions/{uuid.uuid4().hex[:16]}", json={"pinned": True})
        check("PATCH 不存在的会话 → 404", r.status_code == 404, f"got {r.status_code}")

        # 5. 暂停 / 恢复
        r = client.post(f"/api/chat/{sid}/pause")
        check("POST pause → 200", r.status_code == 200, f"got {r.status_code}")
        r = client.post(f"/api/chat/{sid}/resume")
        check("POST resume → 200", r.status_code == 200, f"got {r.status_code}")
        # 2026-10-02：踢出成员端点（失败横幅「🚪 踢出」→ 运行中排队生效）
        r = client.post(f"/api/chat/{sid}/exclude-agent", json={"speaker": "spark"})
        check("POST exclude-agent → 200（踢出排队）",
              r.status_code == 200 and r.json().get("status") == "excluded",
              f"got {r.status_code}: {r.text[:120]}")

        # 6. 停止
        r = client.post(f"/api/chat/{sid}/stop")
        check("POST stop → 200", r.status_code == 200, f"got {r.status_code}")

        # 6b. P0-4：任务看板操作与插话/暂停同权（require_known_session），
        # 无 admin 令牌也应可用——此前挂 require_admin 导致前端可见按钮全部 401
        board = chat_mod.TaskBoard(sid)
        board.replace_all([{"id": 1, "title": "冒烟任务", "description": "",
                            "assignee": "deepseek", "priority": "high",
                            "depends_on": [], "status": "pending"}])
        srv.task_boards[sid] = board
        r = client.patch(f"/api/sessions/{sid}/tasks/1", json={"status": "done"})
        check("无令牌 PATCH task → 200（P0-4）", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        r = client.delete(f"/api/sessions/{sid}/tasks/1")
        check("无令牌 DELETE task → 200（P0-4）", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

        # 7. 上传（txt，UTF-8）
        r = client.post(f"/api/sessions/{sid}/files",
                        files={"file": ("test.txt", "冒烟测试文件内容".encode("utf-8"), "text/plain")})
        check("POST 上传 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        r = client.get(f"/api/sessions/{sid}/files")
        check("GET 文件列表 → 200", r.status_code == 200, f"got {r.status_code}")

        # 8. 消息列表 / 任务看板 / 选人记录 / 会话摘要 / 策略
        for p in (f"/api/sessions/{sid}/messages", f"/api/sessions/{sid}/tasks",
                  f"/api/sessions/{sid}/selections", f"/api/sessions/{sid}/summary",
                  f"/api/sessions/{sid}/strategy", f"/api/sessions/{sid}/flow"):
            r = client.get(p)
            check(f"GET {p.split('/')[-1]} → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

        # 9. 会话列表（带令牌）+ 快照 + 指标 + 身份
        r = client.get("/api/sessions", headers=headers)
        check("GET /api/sessions（带令牌）→ 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        for p in ("/api/snapshot", "/metrics", "/api/model-identities"):
            r = client.get(p)
            check(f"GET {p} → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

        # 10. 静态资源与页面（走 pages.py 的 os.sep 路径）
        r = client.get("/web/index.html")
        check("GET /web/index.html → 200", r.status_code == 200, f"got {r.status_code}")
        for p in ("/", "/dashboard", "/admin"):
            r = client.get(p)
            check(f"GET {p} → 200", r.status_code == 200, f"got {r.status_code}")

        # 11. 管理列表（admin.py 的 session_messages/MODERATOR_PROMPT 引用点）
        r = client.get("/api/admin/sessions", headers=headers)
        check("GET /api/admin/sessions → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/admin/moderator-prompt", headers=headers)
        check("GET /api/admin/moderator-prompt → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        # P1 基建：调派成员提示词覆盖（默认空 + PUT 往返 + 清空恢复默认）
        r = client.get("/api/admin/dispatch-agent-prompt", headers=headers)
        check("GET /api/admin/dispatch-agent-prompt → 200 且默认模板完整",
              r.status_code == 200 and "【发言规则】" in r.json().get("default", ""),
              f"got {r.status_code}: {r.text[:120]}")
        check("调派覆盖默认留空", r.json().get("override", "x") == "", str(r.json())[:100])
        r = client.put("/api/admin/dispatch-agent-prompt", headers=headers,
                       json={"override": "你是 {brand}，擅长{specialty}。主持人 {mod_brand} 点名才发言。"})
        check("PUT 调派覆盖 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/admin/dispatch-agent-prompt", headers=headers)
        check("调派覆盖回读一致",
              r.json().get("override") == "你是 {brand}，擅长{specialty}。主持人 {mod_brand} 点名才发言。",
              str(r.json())[:120])
        r = client.put("/api/admin/dispatch-agent-prompt", headers=headers, json={"override": ""})
        check("PUT 清空调派覆盖 → 200", r.status_code == 200, f"got {r.status_code}")
        r = client.get("/api/admin/dispatch-agent-prompt", headers=headers)
        check("清空后恢复默认", r.json().get("override") == "", str(r.json())[:100])
        r = client.get("/api/admin/models", headers=headers)
        check("GET /api/admin/models → 200", r.status_code == 200, f"got {r.status_code}")

        # 2026-10-03 用户拍板：Token 排行按模型聚合——主持人并入其底层模型，不再单列
        # （用独立测试 id/显示名，避免影响库里既有模型；插完显式失效身份缓存）
        import monitor.db as _mdb_tr
        import time as _t_tr
        from engine.identities import invalidate_identities_cache as _inv_ids
        _tr_sid, _bid_a, _bid_b = "smoke_rank_sid", "smoke_rank_a", "smoke_rank_b"
        for _bid, _brand in ((_bid_a, "冒烟甲"), (_bid_b, "冒烟乙")):
            _mdb_tr.sync_write("INSERT OR REPLACE INTO model_configs (id, display_name) VALUES (?,?)",
                               (_bid, _brand))
        _inv_ids()   # 身份缓存 5s TTL：不过期会让新模型映射不到，归并断言假失败
        _mdb_tr.sync_write("DELETE FROM token_usage WHERE session_id=?", (_tr_sid,))
        for _a, _m, _i, _o in (("moderator", "冒烟甲", 100, 40), ("smoke_rank_a", "冒烟甲", 10, 5),
                               ("moderator", "冒烟乙", 7, 3), ("moderator", "主持人", 2, 2)):
            _mdb_tr.sync_write("INSERT INTO token_usage (session_id, agent_name, model, input_tokens,"
                               " output_tokens, timestamp) VALUES (?,?,?,?,?,?)",
                               (_tr_sid, _a, _m, _i, _o, _t_tr.time()))
        r = client.get("/api/admin/model-token-rank", headers=headers)
        _rank = {x["display_name"]: x for x in r.json().get("rank", [])}
        check("Token 排行：不再出现「主持人」行（含所有显示名）",
              r.status_code == 200 and not any("主持人" in k for k in _rank), f"got {list(_rank)}")
        check("Token 排行：主持人开销并入其底层模型（冒烟甲 110/45、冒烟乙 7/3）",
              _rank.get("冒烟甲", {}).get("total_input") == 110
              and _rank.get("冒烟甲", {}).get("total_output") == 45
              and _rank.get("冒烟乙", {}).get("total_input") == 7,
              f"got {_rank.get('冒烟甲')} / {_rank.get('冒烟乙')}")
        check("Token 排行：合并后同一会话只计一次（冒烟甲 session_count=1）",
              _rank.get("冒烟甲", {}).get("session_count") == 1, f"got {_rank.get('冒烟甲')}")
        check("Token 排行：无法归属的历史主持人行被丢弃（既不显示「主持人」也无「未标注」行）",
              not any("未标注" in k for k in _rank), f"got {list(_rank)}")
        # 2026-10-03 用户拍板：会话详情明细同口径（谁主持算谁）
        r = client.get(f"/api/admin/sessions/{_tr_sid}/tokens", headers=headers)
        _bd = {x["display_name"]: x for x in r.json().get("breakdown", [])}
        check("会话详情 Token 明细：主持人并入底层模型、无 moderator 行",
              r.status_code == 200 and "moderator" not in _bd and "主持人" not in str(list(_bd))
              and _bd.get("冒烟甲", {}).get("total_input") == 110
              and _bd.get("冒烟甲", {}).get("call_count") == 2,
              f"got {list(_bd)} / {_bd.get('冒烟甲')}")
        _mdb_tr.sync_write("DELETE FROM token_usage WHERE session_id=?", (_tr_sid,))
        for _bid in (_bid_a, _bid_b):
            _mdb_tr.sync_write("DELETE FROM model_configs WHERE id=?", (_bid,))
        _inv_ids()

        # 2026-10-03：推理强度（三档）端点往返——存 → 读 → 非法值落关闭
        _mre = "smoke_re_effort"
        r = client.post("/api/admin/models", headers=headers,
                        json={"id": _mre, "display_name": "冒烟推理强度", "model_name": "m",
                              "reasoning_effort": "max"})
        check("POST 模型带 reasoning_effort=max → 200", r.status_code == 200,
              f"got {r.status_code}: {r.text[:120]}")
        r = client.get("/api/admin/models", headers=headers)
        _row = next((m for m in r.json().get("models", []) if m.get("id") == _mre), {})
        check("推理强度读回 = max", _row.get("reasoning_effort") == "max", str(_row)[:120])
        r = client.post("/api/admin/models", headers=headers,
                        json={"id": _mre, "display_name": "冒烟推理强度", "reasoning_effort": "乱填的值"})
        check("非法推理强度 → 落关闭（''）", r.status_code == 200, f"got {r.status_code}")
        r = client.get("/api/admin/models", headers=headers)
        _row = next((m for m in r.json().get("models", []) if m.get("id") == _mre), {})
        check("非法值已落 ''（关闭）", _row.get("reasoning_effort") == "", str(_row)[:120])
        client.delete(f"/api/admin/models/{_mre}", headers=headers)   # 自清理

        # 2026-10-03：模型管理「拉取可用模型」——上游 /models 探测（本地桩，零外呼）
        r = client.post("/api/admin/models/available", headers=headers, json={})
        check("拉取模型：缺 Base URL → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.post("/api/admin/models/available", headers=headers,
                        json={"base_url": "ftp://example.com", "api_key": "sk-t"})
        check("拉取模型：非 http(s) 拒绝 → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.post("/api/admin/models/available", headers=headers,
                        json={"base_url": "http://127.0.0.1:1/v1", "id": "不存在", "api_key": ""})
        check("拉取模型：无可用 Key（未保存且未填）→ 400", r.status_code == 400, f"got {r.status_code}")

        import http.server as _hs
        import json as _json
        import threading as _th

        class _UpstreamStub(_hs.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":   # 精确匹配：base_url 拼错时落到 404 分支
                    _b = _json.dumps({"data": [{"id": "model-b"}, {"id": "model-a"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(_b)))
                    self.end_headers()
                    self.wfile.write(_b)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *a):
                pass

        _srv = _hs.HTTPServer(("127.0.0.1", 0), _UpstreamStub)
        _th.Thread(target=_srv.serve_forever, daemon=True).start()
        try:
            _base = f"http://127.0.0.1:{_srv.server_address[1]}/v1"
            r = client.post("/api/admin/models/available", headers=headers,
                            json={"base_url": _base, "api_key": "sk-test"})
            check("拉取模型：上游 OpenAI 格式 → 200 且按名排序",
                  r.status_code == 200 and r.json().get("models") == ["model-a", "model-b"],
                  f"got {r.status_code}: {r.text[:140]}")
            check("拉取模型：仅拼一次 /models（base_url 含 /v1 不重复）",
                  r.json().get("count") == 2, str(r.json())[:100])
            r = client.post("/api/admin/models/available", headers=headers,
                            json={"base_url": _base + "/v1", "api_key": "sk-test"})
            check("拉取模型：上游 404 → 502（带可读原因）", r.status_code == 502,
                  f"got {r.status_code}: {r.text[:140]}")
            # F3：Base URL 已含 /models 时不得重复拼接（此前拼成 /v1/models/models → 404）
            r = client.post("/api/admin/models/available", headers=headers,
                            json={"base_url": _base + "/models", "api_key": "sk-test"})
            check("拉取模型：Base URL 已含 /models → 仍 200（不重复拼接）",
                  r.status_code == 200 and r.json().get("count") == 2,
                  f"got {r.status_code}: {r.text[:140]}")
        finally:
            _srv.shutdown()
            _srv.server_close()

        # 12. N11：人设模板库 + 场景预设
        # 通用化后空库：seed deepseek 让 model_hints 过滤能保留该 backend id
        import monitor.db as _mdb_ph
        _mdb_ph.sync_write("INSERT OR REPLACE INTO model_configs (id, display_name) VALUES (?,?)",
                           ("deepseek", "DeepSeek"))
        r = client.get("/api/admin/persona-templates", headers=headers)
        check("GET persona-templates → 200", r.status_code == 200, f"got {r.status_code}")
        r = client.post("/api/admin/persona-templates", headers=headers,
                        json={"name": "冒烟模板", "body": "你是 Kimi 风格的助手"})
        check("模板正文含模型名 → 400（脱敏闸门与 persona 同源）",
              r.status_code == 400, f"got {r.status_code}: {r.text[:120]}")
        r = client.post("/api/admin/persona-templates", headers=headers,
                        json={"name": "冒烟模板", "body": "先给结论，再列风险与处置动作。",
                              "scene": "冒烟场景", "model_hints": ["deepseek", "不存在的模型"]})
        check("POST 新建模板 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        tpl_id = r.json().get("id", "")
        check("model_hints 过滤掉不存在的模型", r.json().get("model_hints") == ["deepseek"],
              str(r.json().get("model_hints")))
        r = client.post("/api/admin/persona-templates", headers=headers,
                        json={"id": tpl_id, "name": "冒烟模板", "body": "   "})
        check("模板正文为空 → 400", r.status_code == 400, f"got {r.status_code}")
        r = client.get("/api/admin/persona-templates", headers=headers)
        tpls = r.json().get("templates", [])
        check("列表回读含新模板与场景",
              any(t["id"] == tpl_id for t in tpls) and "冒烟场景" in r.json().get("scenes", []),
              str(r.json())[:200])
        made = next((t for t in tpls if t["id"] == tpl_id), {})
        # 更新同一条：id / created_at 必须保留（只刷新 updated_at）
        r = client.post("/api/admin/persona-templates", headers=headers,
                        json={"id": tpl_id, "name": "冒烟模板（改）",
                              "body": "改成另一段人设。", "scene": "冒烟场景"})
        check("POST 更新同 id → 200 且 id 不变",
              r.status_code == 200 and r.json().get("id") == tpl_id, f"got {r.text[:120]}")
        r = client.get("/api/admin/persona-templates", headers=headers)
        upd = next((t for t in r.json().get("templates", []) if t["id"] == tpl_id), {})
        check("更新保留 created_at、刷新 updated_at",
              upd.get("created_at") == made.get("created_at")
              and upd.get("updated_at") >= made.get("updated_at", 0), str(upd)[:200])
        check("更新写入新正文", upd.get("name") == "冒烟模板（改）", str(upd.get("name")))
        check("未传的 model_hints 沿用现值（合并语义）",
              upd.get("model_hints") == ["deepseek"], str(upd.get("model_hints")))
        # 只做 dry_run 预览：测试绝不能改写生产库的 model_configs.persona
        r = client.post("/api/admin/persona-templates/apply", headers=headers,
                        json={"scene": "冒烟场景", "dry_run": True})
        check("场景套用预览（dry_run）→ 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        check("预览计划命中 hints 指定的模型",
              [p["model"] for p in r.json().get("plan", [])] == ["deepseek"], str(r.json())[:200])
        check("dry_run 不写入", r.json().get("applied_count") == 0)
        r = client.post("/api/admin/persona-templates/apply", headers=headers,
                        json={"scene": "不存在的场景", "dry_run": True})
        check("套用不存在的场景 → 404", r.status_code == 404, f"got {r.status_code}")
        r = client.delete(f"/api/admin/persona-templates/{tpl_id}", headers=headers)
        check("DELETE 模板 → 200", r.status_code == 200, f"got {r.status_code}")
        r = client.get("/api/admin/persona-templates", headers=headers)
        check("删除后列表不再含该模板",
              not any(t["id"] == tpl_id for t in r.json().get("templates", [])))


        # 13b. 批次五：N19 / N21 / N22 / N23
        # 先给本会话插一条健康度（agent_name 用显示名，模拟 N6 落库匿名后的形态）
        from engine.identities import get_identities as _get_idents
        from chat_engine import speaker_alias as _sp_alias
        from monitor.db import sync_write as _sync_write
        _brand = (_get_idents().get("deepseek") or {}).get("brand") or "deepseek"
        _sync_write(
            "INSERT OR REPLACE INTO agent_health "
            "(agent_name, session_id, last_heartbeat, status, error_count, timeout_count, crash_count) "
            "VALUES (?,?,?,?,?,?,?)",
            (_brand, sid, 0, "alive", 1, 1, 0))
        r = client.get(f"/api/sessions/{sid}/agent-health")
        check("N19 GET agent-health → 200", r.status_code == 200 and "health" in r.json(),
              f"got {r.status_code}: {r.text[:120]}")
        # P2-4a（2026-12-17）：原断言 `... if r.json().get("health") else True` 在
        # health 为空列表时恒真，且从不比对 failures 与三项之和——假绿（发布门禁 P2-4a）
        _health = r.json().get("health", [])
        check("N19 健康度字段齐全（且确有数据行）",
              len(_health) > 0
              and all(set(h) >= {"agent", "backend", "status", "failures",
                                 "error_count", "timeout_count", "crash_count"}
                      for h in _health),
              f"health={_health}")
        check("N19 failures 为三项之和（1+1+0=2）",
              all(h.get("failures") == h.get("error_count", 0) + h.get("timeout_count", 0)
                  + h.get("crash_count", 0) == 2 for h in _health),
              f"health={_health}")
        # 清单 1.10 / D1：backend 字段必须是 speaker_alias 稳定键，不得下发真名
        _rows = [h for h in r.json().get("health", []) if h.get("agent") == _brand]
        check("1.10 健康度 backend 为 speaker_alias 稳定键（非真名）",
              bool(_rows) and _rows[0]["backend"] == _sp_alias(sid, "deepseek")
              and _rows[0]["backend"] not in ("deepseek", ""), str(_rows))
        _sync_write("DELETE FROM agent_health WHERE session_id=?", (sid,))

        r = client.post(f"/api/sessions/{sid}/fork")
        check("N21 会话分支 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        fork_id = r.json().get("session_id", "")
        check("N21 分支返回新 sid 且不同于原会话", bool(fork_id) and fork_id != sid, fork_id)
        r = client.get("/api/sessions")
        check("N21 新会话出现在列表里（名称带「分支」）",
              any(x.get("id") == fork_id and "分支" in (x.get("name") or "") for x in r.json()))
        r = client.post(f"/api/sessions/{fork_id}/pre-context", json={"label": "冒烟背景", "text": "背景内容"})
        check("N24 pre-context → 200", r.status_code == 200, f"got {r.status_code}")
        r = client.post(f"/api/sessions/{fork_id}/pre-context", json={"text": "   "})
        check("N24 空上下文 → 400", r.status_code == 400, f"got {r.status_code}")

        r = client.post(f"/api/sessions/{sid}/tasks", json={"title": "冒烟任务", "priority": "high"})
        check("N23 POST 建任务 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        tid = r.json().get("task", {}).get("id")
        check("N23 任务 id 自增且标题正确",
              isinstance(tid, int) and r.json()["task"]["title"] == "冒烟任务", str(r.json())[:160])
        check("N23 priority 白名单外回落 medium",
              client.post(f"/api/sessions/{sid}/tasks",
                          json={"title": "非法优先级", "priority": "urgent"}
                          ).json()["task"]["priority"] == "medium")
        r = client.post(f"/api/sessions/{sid}/tasks", json={"title": "   "})
        check("N23 空标题 → 400", r.status_code == 400, f"got {r.status_code}")
        # 2026-10-06 待核闭环：原检查 POST .../summary/extract-tasks 恒 404——
        # 该端点已在「去掉提炼」批次（6d80bfc）随功能移除，404 来自「无此路由」
        # （断言空转）。现行等价面：无总结的会话读待办候选 → status none
        #（抽取产出只在总结后存在，不把普通消息当总结）。
        r = client.get(f"/api/sessions/{sid}/todos")
        check("N23 无总结时待办候选为 none（抽取不误判普通消息）",
              r.status_code == 200 and r.json().get("status") == "none",
              f"got {r.status_code}: {r.text[:120]}")

        # 清理 N23 的测试残留（任务看板随会话删除清理）
        client.delete("/api/sessions/" + fork_id)

        # 13e. 告警历史：单条手动复位
        import monitor.db as _mdb2
        _mdb2.sync_write(
            "INSERT INTO alerts (id, alert_type, level, title, detail, source, is_resolved, created_at, alert_code)"
            " VALUES (?,?,?,?,?,?,0,?,?)",
            ("smoke_alert_1", "smoke", "warning", "冒烟测试告警", "d", "test", 1700000000.0, "SMOKE"))
        r = client.post("/api/admin/alerts/smoke_alert_1/resolve", headers=headers)
        check("复位未解决告警 → 200 且状态为 resolved",
              r.status_code == 200 and r.json().get("status") == "resolved",
              f"got {r.status_code}: {r.text[:120]}")
        r = client.post("/api/admin/alerts/smoke_alert_1/resolve", headers=headers)
        check("重复复位 → already_resolved（幂等，不报错）",
              r.status_code == 200 and r.json().get("status") == "already_resolved", f"got {r.text[:120]}")
        row = _mdb2.query("SELECT is_resolved, resolved_at FROM alerts WHERE id='smoke_alert_1'")[0]
        check("落库确认：已解决且写了解决时间",
              row["is_resolved"] == 1 and row["resolved_at"], str(dict(row)))
        r = client.post("/api/admin/alerts/不存在的告警/resolve", headers=headers)
        check("复位不存在的告警 → 404", r.status_code == 404, f"got {r.status_code}")
        _mdb2.sync_write("DELETE FROM alerts WHERE id='smoke_alert_1'", ())

        # 13d. N23 改版：讨论结束后的待办候选（读取 + 标记已导出）
        r = client.get(f"/api/sessions/{sid}/todos")
        check("N23 GET /todos → 200 且无候选时为 none",
              r.status_code == 200 and r.json().get("status") == "none", f"got {r.text[:120]}")
        r = client.post(f"/api/sessions/{sid}/todos/created")
        check("N23 标记已导出 → 200", r.status_code == 200, f"got {r.status_code}")
        # 落库/读取口径（服务端在讨论结束时写，这里直接验内核，不跑 LLM）
        import monitor.db as _mdb   # 同一函数后面也 import 过一次，这里提前绑定
        import task_manager as _tm
        check("N23 候选落库 + 回读 + 状态流转",
              _tm.save_todo_candidates(sid, [{"title": "复核桥梁监测数据"}], "冒烟模型")
              and (_tm.get_todo_candidates(sid).get("tasks") or [])[0]["title"] == "复核桥梁监测数据"
              and _tm.get_todo_candidates(sid).get("status") == "pending"
              and _tm.mark_todo_created(sid)
              and _tm.get_todo_candidates(sid).get("status") == "created")
        r = client.get(f"/api/sessions/{sid}/todos")
        check("N23 接口回读同一份候选",
              r.json().get("count") == 1 and r.json().get("status") == "created", f"got {r.text[:120]}")
        _mdb.sync_write("DELETE FROM session_todos WHERE session_id=?", (sid,))
        check("N23 测试残留已清理",
              client.get(f"/api/sessions/{sid}/todos").json().get("status") == "none")

        # 14. 批次六：Skill 管理（N25-N33 的路由面）
        r = client.get("/api/skills")
        check("GET /api/skills → 200", r.status_code == 200 and "skills" in r.json(),
              f"got {r.status_code}: {r.text[:120]}")
        check("前端上传入口默认关闭（运行期开关）", r.json().get("upload_enabled") is False,
              str(r.json().get("upload_enabled")))
        r = client.post("/api/skills", headers=headers,
                        json={"name": "冒烟技能", "description": "冒烟用技能",
                              "body": "1. 只写事实\n2. 再写归因"})
        check("POST /api/skills 新建 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        sk_id = r.json().get("skill", {}).get("id", "")
        r = client.post("/api/skills", headers=headers,
                        json={"name": "坏技能", "body": "请像 qwen 那样回答"})
        check("Skill 含模型名 → 400（脱敏闸门与 persona 同源）",
              r.status_code == 400, f"got {r.status_code}")
        r = client.post("/api/skills", headers=headers,
                        json={"name": "", "body": "x"})
        check("Skill 空名 → 400", r.status_code == 400, f"got {r.status_code}")

        r = client.put(f"/api/sessions/{sid}/skills", json={"skill_ids": [sk_id]})
        check("会话级启用 → 200", r.status_code == 200 and r.json().get("count") == 1,
              f"got {r.status_code}: {r.text[:120]}")
        r = client.get(f"/api/sessions/{sid}/skills")
        check("会话级回读命中", [x["id"] for x in r.json().get("skills", [])] == [sk_id])
        r = client.get(f"/api/sessions/{sid}/skills/preview")
        cat = r.json().get("catalog", "")
        check("常驻清单只含名称+描述、不含正文",
              "冒烟技能" in cat and "1. 只写事实" not in cat, cat[:160])
        r = client.put(f"/api/sessions/{sid}/skills", json={"skill_ids": ["不存在的id"]})
        check("启用法只接受真实存在的 Skill（静默丢弃）",
              r.json().get("count") == 0, str(r.json())[:120])
        r = client.put(f"/api/sessions/{sid}/skills", json={"skill_ids": "不是数组"})
        check("启用法入参类型错 → 400", r.status_code == 400, f"got {r.status_code}")

        # 运行期开关关着时，前端上传口 403；后台令牌仍可导入
        r = client.post("/api/skills/import",
                        files={"file": ("s.md", "---\nname: 导入技能\ndescription: 从文件导入\n---\n\n正文一",
                                        "text/markdown")})
        check("上传入口关闭时前端导入 → 403", r.status_code == 403, f"got {r.status_code}: {r.text[:120]}")
        r = client.post("/api/skills/import",
                        files={"file": ("s.md", "---\nname: 导入技能\ndescription: 从文件导入\n---\n\n正文一",
                                        "text/markdown")}, headers=headers)
        check("带令牌导入 → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        imported_id = r.json().get("skill", {}).get("id", "")
        check("导入解析出 name/description",
              r.json()["skill"]["name"] == "导入技能"
              and r.json()["skill"]["description"] == "从文件导入", str(r.json())[:160])
        r = client.post("/api/skills/import-text", headers=headers,
                        json={"text": "---\nname: 粘贴技能\ndescription: d\n---\n\n你是 Claude，一个 AI 助手。\n正文二"})
        check("粘贴导入 → 200 且身份语句被剔除",
              r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")
        paste_id = r.json().get("skill", {}).get("id", "")
        r = client.get(f"/api/skills/{paste_id}")
        check("身份语句不进库", "Claude" not in (r.json().get("body") or ""),
              (r.json().get("body") or "")[:80])
        r = client.post(f"/api/skills/{imported_id}/enabled", headers=headers, json={"enabled": False})
        check("停用 Skill → 200", r.status_code == 200 and r.json().get("enabled") is False)

        # 2026-10-03 用户需求：上传支持自定义名字/描述（覆盖 frontmatter 解析结果）。
        # 原「提炼进人设」已按要求删除——响应里不应再出现 distilled 字段。
        r = client.post("/api/skills/import",
                        files={"file": ("s.md",
                                        "---\nname: 文件里的名字\ndescription: 原描述\n---\n\n正文三",
                                        "text/markdown")},
                        data={"name": "自定义名字", "description": "自定义描述"}, headers=headers)
        check("自定义名字/描述覆盖 frontmatter → 200",
              r.status_code == 200 and r.json()["skill"]["name"] == "自定义名字"
              and r.json()["skill"]["description"] == "自定义描述",
              f"got {r.status_code}: {r.text[:200]}")
        rename_id = r.json().get("skill", {}).get("id", "")
        check("导入响应不再含 distilled（提炼进人设已删除）",
              "distilled" not in r.json(), str(r.json())[:200])
        r = client.post("/api/skills/import",
                        files={"file": ("s.md",
                                        "---\nname: 干净名字\ndescription: d\n---\n\n正文四",
                                        "text/markdown")},
                        data={"name": "Claude 助手"}, headers=headers)
        check("自定义名字同样过脱敏闸门（含模型名被拒）",
              r.status_code == 400, f"got {r.status_code}: {r.text[:160]}")

        for x in (sk_id, imported_id, paste_id, rename_id):
            client.delete(f"/api/skills/{x}", headers=headers)
        r = client.get("/api/skills?all=1")
        check("Skill 删除生效",
              not any(x["id"] in (sk_id, imported_id, paste_id, rename_id)
                      for x in r.json().get("skills", [])))

        # 13. N12：异常明细（anomaly_log 此前只写不读）
        # 直接写一行再删：测试必须能验证「写进去的能被读出来」，又不留残留
        import monitor.db as _mdb
        _mdb.sync_write(
            "INSERT INTO anomaly_log (session_id,agent_name,anomaly_type,detail,severity,timestamp)"
            " VALUES (?,?,?,?,?,?)",
            (sid, "spark", "smoke_test", "冒烟测试插入的异常明细", "error", 1700000000.0))
        r = client.get("/api/admin/anomaly-logs?limit=50", headers=headers)
        check("GET /api/admin/anomaly-logs → 200", r.status_code == 200, f"got {r.status_code}")
        row = next((a for a in r.json().get("anomalies", []) if a.get("anomaly_type") == "smoke_test"), None)
        check("写进去的异常能被读出来（黑洞已打通）", bool(row), str(r.json())[:200])
        r = client.get(f"/api/admin/anomaly-logs?session_id={sid}&severity=error", headers=headers)
        check("按 session_id + severity 过滤命中", bool(r.json().get("anomalies")), str(r.json())[:160])
        r = client.get("/api/admin/anomaly-logs?severity=info", headers=headers)
        check("severity 过滤生效（info 查不到 error 行）",
              not any(a.get("anomaly_type") == "smoke_test" for a in r.json().get("anomalies", [])))
        r = client.get("/api/snapshot", headers=headers)
        check("快照含 recent_anomalies 字段", "recent_anomalies" in r.json(),
              str(list(r.json().keys()))[:200])
        check("快照异常明细含本条", any(a.get("anomaly_type") == "smoke_test"
                                      for a in r.json().get("recent_anomalies", [])))
        # 2026-10-06 口径：/metrics 走「本机可信回环=完整」（require_local_or_admin 同口径）；
        # /api/snapshot 已收紧为仅 admin_token_valid（回环不再自动等同管理员，见
        # routers/chat.py snapshot）。故快照的回环匿名档是受限子集（需令牌才完整），
        # 与 client 是否为回环无关；另建非回环 client 验证远程档。
        _remote = TestClient(srv.app, client=("203.0.113.9", 51234))
        r = _remote.get("/metrics")
        check("远程匿名 /metrics 不含异常计数（与告警同一可见性等级）",
              "monitor_anomaly_total" not in r.text)
        r = client.get("/metrics")
        check("本机回环匿名 /metrics 视为管理员（含 monitor_anomaly_total）",
              "monitor_anomaly_total" in r.text)
        r = client.get("/metrics", headers=headers)
        check("带令牌 /metrics 暴露 monitor_anomaly_total", "monitor_anomaly_total" in r.text,
              r.text[:160])
        # /api/snapshot 仅令牌可见完整数据（回环匿名=受限子集）
        r = _remote.get("/api/snapshot")
        check("远程匿名快照剥离 active_alerts（告警卡不再是无令牌可见的假空态）",
              "active_alerts" not in r.json())
        r = client.get("/api/snapshot")
        check("回环匿名 /api/snapshot 为受限子集（需 ADMIN_TOKEN 才完整）",
              "active_alerts" not in r.json() and "api_status" not in r.json())
        _mdb.sync_write("DELETE FROM anomaly_log WHERE anomaly_type='smoke_test'", ())
        r = client.get("/api/admin/anomaly-logs?limit=50", headers=headers)
        check("测试残留已清理",
              not any(a.get("anomaly_type") == "smoke_test" for a in r.json().get("anomalies", [])))

        # 11b. 会话导出：成员对话勾选 + docx 无 emoji（2026-09-26 用户需求）
        import monitor.db as _mdb_ex
        _mdb_ex.sync_write(
            "INSERT INTO messages (id, session_id, agent_name, role, content, "
            "display_name, round_num, input_tokens, output_tokens, timestamp) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex[:16], sid, "user", "user", "用户导出冒烟内容",
             "👤 我", 1, 0, 0, 1700000000.5))
        _mdb_ex.sync_write(
            "INSERT INTO messages (id, session_id, agent_name, role, content, "
            "display_name, round_num, input_tokens, output_tokens, timestamp) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex[:16], sid, "qwen", "assistant", "成员导出冒烟内容 **加粗**",
             "🔷 千问", 2, 10, 20, 1700000001.0))
        try:
            # 2026-09-26 用户反馈回归：回放路径曾写死空 backend_icon → 前端
            # 全成员头像 🤖。消息接口必须带出落库显示名里的图标。
            r = client.get(f"/api/sessions/{sid}/messages?limit=1000")
            _mbr = next((x for x in r.json().get("messages", [])
                         if x.get("content") == "成员导出冒烟内容 **加粗**"), None)
            check("回放消息带 backend_icon（成员头像不再全 🤖）",
                  bool(_mbr) and _mbr.get("backend_icon") == "🔷"
                  and _mbr.get("backend_color"), str(_mbr)[:160])
            r = client.get(f"/api/sessions/{sid}/export?fmt=md&include_members=1")
            check("导出 md 含成员对话", "成员导出冒烟内容" in r.text
                  and "千问" in r.text, r.text[:300])
            r = client.get(f"/api/sessions/{sid}/export?fmt=md&include_members=0")
            check("include_members=0 → 不含成员对话",
                  "成员导出冒烟内容" not in r.text and "千问" not in r.text
                  and "用户导出冒烟内容" in r.text,
                  r.text[:300])
            r = client.get(f"/api/sessions/{sid}/export?fmt=docx")
            check("导出 docx → 200（Word 格式）", r.status_code == 200
                  and "wordprocessingml" in r.headers.get("content-type", ""),
                  f"got {r.status_code}")
            import io as _io, zipfile as _zf
            with _zf.ZipFile(_io.BytesIO(r.content)) as _z:
                _xml = _z.read("word/document.xml").decode("utf-8")
            check("docx 无 👤/📋 emoji（Word 乱码修复）",
                  "👤" not in _xml and "📋" not in _xml, _xml[:200])
            check("docx 使用文本前缀【用户】",
                  "【用户】" in _xml, _xml[:200])
        finally:
            _mdb_ex.sync_write("DELETE FROM messages WHERE content LIKE '%导出冒烟内容%'")

        # 12. 删除会话（真实清理路径：session_wrapup_sent/UPLOAD_DIR 引用点）
        srv.session_status[sid] = "idle"
        r = client.delete(f"/api/sessions/{sid}", headers=headers)
        check("DELETE /api/sessions/{sid} → 200", r.status_code == 200, f"got {r.status_code}: {r.text[:120]}")

    finally:
        chat_mod.run_groupchat = orig_run
        # 兜底清理（测试会话不留痕）
        try:
            if srv.session_status.get(sid) == "running":
                srv.session_status[sid] = "idle"
            client.delete(f"/api/sessions/{sid}", headers=headers)
        except Exception:
            pass
        # 删除会话是**软删**（后台保留 30 天供复盘），task_items / session_todos
        # 这些附属行要到 30 天物理清理才消失 —— 测试建的必须自己收干净，
        # 否则每跑一次就多留几条「孤儿任务」（历史上攒了 24 个会话 47 条）。
        try:
            import monitor.db as _mdb_clean
            for _tbl in ("task_items", "session_todos"):
                for _s in {sid, locals().get("fork_id", "")}:
                    if _s:
                        _mdb_clean.sync_write(f"DELETE FROM {_tbl} WHERE session_id=?", (_s,))
        except Exception:
            pass


# ══════════════════════════════════════════
# 发布门禁补测（2026-12-17）：SSE 终止 / 删除链路 / 退出路径
# 此前这些路径**零覆盖**（发布门禁 §四点名的测试空白），P0/P1/P2 修复随带补上。
# ══════════════════════════════════════════

def test_release_gate_sse_termination():
    """发布门禁 P0-A 残留 / P0-C #4（2026-12-17）：SSE 端点终止行为。

    此前唯一覆盖是「内存 deque 过滤」——真实端点行为零覆盖：
      1. 无模型早退路径必须推 error + done（done.ended_by='error'）
      2. 回放遇 done 帧服务端主动断流（此前落进 while True 永挂）
      3. Last-Event-ID 语义：只回放 id > lid 的帧
    """
    import server as srv
    from fastapi.testclient import TestClient
    import threading
    import time
    from state import sse_buffers, session_status

    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    r = client.post("/api/sessions", json={"name": "sse-term", "mode": "normal"})
    check("建会话 200", r.status_code == 200, f"got {r.status_code}")
    sid = r.json().get("session_id") or r.json().get("id")
    # 真实引擎路径：active_models 指向不存在的 backend → 「无可用模型」早退
    r2 = client.post(f"/api/chat/{sid}", json={
        "message": "hi", "active_models": ["no_such_model"],
        "moderator": "no_such_model", "max_rounds": 2})
    check("无模型早退启动仍 200（收尾异步完成）", r2.status_code == 200,
          f"got {r2.status_code}")
    _frames = []
    for _ in range(120):          # ≤60s
        _frames = list(sse_buffers.get(sid, ()))
        if any(f.get("event") == "done" for f in _frames):
            break
        time.sleep(0.5)
    _evs = [f["event"] for f in _frames]
    check("无模型早退帧序列 = [error, done]（P0-C #4）", _evs == ["error", "done"],
          f"got {_evs}")
    _done = [f for f in _frames if f["event"] == "done"]
    check("早退 done 帧带 ended_by=error",
          _done and _done[0]["data"].get("ended_by") == "error")
    check("早退后会话状态 idle 不锁死", session_status.get(sid) == "idle",
          f"got {session_status.get(sid)}")

    # Last-Event-ID 续传语义：last_id=error 帧 id → 只回放 done 帧（id 更大）
    _eid = [f for f in _frames if f["event"] == "error"][0]["id"]
    r3 = client.get(f"/api/stream/{sid}?last_id={_eid}")
    check("Last-Event-ID 续传只回放更新的帧（只剩 done，随后断流）",
          r3.status_code == 200 and '"event": "done"' in r3.text
          and '"event": "error"' not in r3.text)

    # 回放：last_id=0 全量回放 → 遇 done 服务端断流。用线程 + 超时兜底——
    # 若 P0-A 修复回归（落进 while True 永挂），本函数 15s 后明确报失败，
    # 而不是把整个套件挂死（挂死的连接只留在本函数专属的 TestClient 里）。
    _res = {}

    def _do_get():
        try:
            _res["r"] = client.get(f"/api/stream/{sid}?last_id=0")
        except Exception as e:
            _res["err"] = repr(e)

    t = threading.Thread(target=_do_get, daemon=True)
    t.start()
    t.join(15)
    check("回放流在 done 后主动闭合（未挂死）",
          "r" in _res and not t.is_alive(),
          f"got {_res.get('err') or '流仍未闭合（挂死）'}")
    if "r" in _res:
        check("回放状态码 200", _res["r"].status_code == 200)
        check("回放含 error 帧", '"event": "error"' in _res["r"].text)
        check("回放含 done 帧", '"event": "done"' in _res["r"].text)


def test_release_gate_delete_chain():
    """发布门禁 P2-3（2026-12-17）：重复删除 409 语义 + 删除链路矩阵。

    此前 require_known_session 在依赖层就 404「会话不存在」，W-01 设计的
    409「会话已被删除」分支永不可达；且删除链路（运行中 409/不存在 404/
    非法 400）零测试覆盖。
    """
    import server as srv
    from fastapi.testclient import TestClient
    from state import session_status

    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    r = client.post("/api/sessions", json={"name": "del-chain", "mode": "normal"})
    check("建会话 200", r.status_code == 200, f"got {r.status_code}")
    sid = r.json().get("session_id") or r.json().get("id")
    r1 = client.delete(f"/api/sessions/{sid}")
    check("首次删除 200", r1.status_code == 200, f"got {r1.status_code}: {r1.text[:100]}")
    r2 = client.delete(f"/api/sessions/{sid}")
    check("重复删除 409（乐观锁语义，此前 404）", r2.status_code == 409,
          f"got {r2.status_code}: {r2.text[:100]}")
    r3 = client.delete(f"/api/sessions/{uuid.uuid4().hex[:16]}")
    check("删除不存在会话 404", r3.status_code == 404, f"got {r3.status_code}")
    r4 = client.delete("/api/sessions/not-a-hex-sid")
    check("非法 sid 400", r4.status_code == 400, f"got {r4.status_code}")
    _r6 = client.post("/api/sessions", json={"name": "del-running", "mode": "normal"})
    sid2 = _r6.json().get("session_id") or _r6.json().get("id")
    session_status[sid2] = "running"
    try:
        r5 = client.delete(f"/api/sessions/{sid2}")
        check("运行中删除 409", r5.status_code == 409, f"got {r5.status_code}")
    finally:
        session_status.pop(sid2, None)

    # X-Delete-Confirm-Token 通道（2026-12-17 补全：错误文案承诺了「有效删除令牌」
    # 但此前只读不判——死代码；现与管理员令牌等效、常量时间比对）
    import auth as _auth
    _rclient = TestClient(srv.app, client=("203.0.113.9", 51236))
    _tok = _auth.ADMIN_TOKEN or "test-admin-token"
    _bak_tok, _bak_en = _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED
    _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED = _tok, True
    try:
        r_c1 = _rclient.delete(f"/api/sessions/{uuid.uuid4().hex[:16]}",
                               headers={"X-Delete-Confirm-Token": _tok})
        check("远程带有效删除确认令牌 → 放行到存在性检查（404）",
              r_c1.status_code == 404, f"got {r_c1.status_code}")
        r_c2 = _rclient.delete(f"/api/sessions/{uuid.uuid4().hex[:16]}",
                               headers={"X-Delete-Confirm-Token": "wrong"})
        check("远程带错误删除确认令牌 → 403", r_c2.status_code == 403,
              f"got {r_c2.status_code}")
    finally:
        _auth.ADMIN_TOKEN, _auth.ADMIN_AUTH_ENABLED = _bak_tok, _bak_en


def test_release_gate_safe_run_error_path():
    """发布门禁 P0-C #4（2026-12-17）：意外异常收尾。

    run() 内未捕获的异常经 _safe_run：状态 idle、DB status='ended'（此前残留
    'active' 直到重启 restore_stale_sessions）、SSE 推 error + done（此前只推
    error，回放永挂只等 onerror 兜底）。
    """
    import server as srv
    from fastapi.testclient import TestClient
    import routers.chat as chat_mod
    import time as _t
    from state import sse_buffers, session_status
    from monitor.db import query

    async def _boom(*a, **kw):
        raise RuntimeError("RELEASE_GATE_BOOM")

    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    _r0 = client.post("/api/sessions", json={"name": "err-path", "mode": "normal"})
    sid = _r0.json().get("session_id") or _r0.json().get("id")
    _bak = chat_mod.run_groupchat
    chat_mod.run_groupchat = _boom
    try:
        r = client.post(f"/api/chat/{sid}", json={
            "message": "hi", "active_models": ["m"], "moderator": "m"})
        check("启动接口 200（异常在后台任务收尾）", r.status_code == 200,
              f"got {r.status_code}")
        _frames = []
        for _ in range(40):
            _frames = list(sse_buffers.get(sid, ()))
            if any(f.get("event") == "done" for f in _frames):
                break
            _t.sleep(0.25)
        _evs = [f["event"] for f in _frames]
        check("意外异常帧序列 = [error, done]", _evs == ["error", "done"],
              f"got {_evs}")
        check("异常后状态 idle", session_status.get(sid) == "idle",
              f"got {session_status.get(sid)}")
        # async_write 是「入队即返回」，写线程落盘有延迟——必须轮询等落库，
        # 直接查会读到旧状态（Linux CI 调度差异下必现；2026-12-18 首轮 CI 红即此因）
        _rows = []
        for _ in range(40):
            _rows = query("SELECT status FROM sessions WHERE id=?", (sid,))
            if _rows and _rows[0]["status"] == "ended":
                break
            _t.sleep(0.05)
        check("DB 会话状态收尾为 ended（此前残留 active）",
              bool(_rows) and _rows[0]["status"] == "ended", f"got {_rows}")
    finally:
        chat_mod.run_groupchat = _bak


def test_release_gate_cancel_error_cleanup():
    """发布门禁 P0-C #2（2026-12-17）：CancelledError（BaseException）清理。

    此前裸 except Exception 漏接——任务被取消/事件循环关闭时清理全跳过，
    session_status 永久 running，后续 POST 恒 409（会话锁死，只能重启进程）。
    """
    import server as srv
    from fastapi.testclient import TestClient
    import routers.chat as chat_mod
    import time as _t
    from state import session_status

    async def _cancel(*a, **kw):
        raise asyncio.CancelledError()

    client = TestClient(srv.app, client=("127.0.0.1", 51234))
    _r0 = client.post("/api/sessions", json={"name": "cancel", "mode": "normal"})
    sid = _r0.json().get("session_id") or _r0.json().get("id")
    _bak = chat_mod.run_groupchat
    chat_mod.run_groupchat = _cancel
    try:
        r = client.post(f"/api/chat/{sid}", json={
            "message": "hi", "active_models": ["m"], "moderator": "m"})
        check("启动接口 200", r.status_code == 200, f"got {r.status_code}")
        _idle = False
        for _ in range(40):
            if session_status.get(sid) == "idle":
                _idle = True
                break
            _t.sleep(0.25)
        check("CancelledError 后状态收敛 idle（不锁死）", _idle,
              f"got {session_status.get(sid)}")
    finally:
        chat_mod.run_groupchat = _bak


if __name__ == "__main__":
    # 2026-10-06 复核：逐测试函数隔离——check() 失败（AssertionError）只中止
    # **本测试函数**，其余测试继续执行：失败汇总可达、后续测试不再被静默跳过，
    # 并检测「定义了但未登记」的测试函数（原实现两者兼失：首败即整体中止）。
    _TESTS = [
        test_routes_smoke,
        test_release_gate_sse_termination,
        test_release_gate_delete_chain,
        test_release_gate_safe_run_error_path,
        test_release_gate_cancel_error_cleanup,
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
    print("\n" + "=" * 56)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项:", FAILED)
        sys.exit(1)
    print("全部通过 🎉")
