"""
知识库 — 历史会话浏览 / 关键词检索 / DeepSeek 勾选组合总结 / 导出

LLM 调用内核与上下文组装集中于此，routers/knowledge.py 仅做 HTTP 适配。
总结是用户可见业务数据：落库走 sync_write（写后立即可读）；
token 统计仍走 async_write（监控数据可丢）。

匿名铁律：喂给 LLM 的上下文与 LLM 输出都经 sanitize_model_names 脱敏，
与 grouprun 主持人总结（engine/grouprun.py 的 _run_summary）同一标准。
"""
import hashlib
import json
import re
import time
from threading import Lock

from config.constants import RETRY_BACKOFF
from config.settings import get_llm_config
from chat_engine import (sanitize_model_names, classify_llm_error,
                         is_retryable_error, _stream_timeout)
from engine.identities import estimate_tokens, storage_name  # D3：kb_summaries.model 落库匿名
from redact import scrub_credentials  # C-5：告警/trace 落库前脱敏
from monitor.db import parse_json_field, query, sync_write
from monitor.cost_tracker import CostTracker
from monitor.llm_tracer import LLMTracer

# XML 非法控制字符（保留 \t\n\r）
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _escape_xml(text: str) -> str:
    """过滤 python-docx 无法保存的 XML 非法控制字符。"""
    return _XML_ILLEGAL_CHARS_RE.sub("", text or "")


# ── 上下文与输出上限（防止长会话 prompt 溢出）──
KB_SELECTION_MAX_SESSIONS = 60   # 勾选总结最多覆盖的会话数
KB_SELECTION_DIGEST_MSG_CHARS = 150  # 确定性摘要中每条消息样本截断
KB_SELECTION_MAX_CHARS = 12000   # 勾选总结上下文总字符上限
KB_SUMMARY_MAX_TOKENS = 800      # 单次总结输出上限
KB_TEMPERATURE = 0.3

# 会话 id 合法性过滤（与 routers/chat.py list_sessions 同款，防历史污染行）
_HEX16_GLOB = "[0-9a-f]" * 16
_SID_RE = re.compile(r"[0-9a-f]{16}")

# 成本统计的 agent_name：中文名可直接融入后台 Token 排行（未知名会原样显示）
KB_COST_AGENT = "知识库总结"

SELECTION_SYSTEM_PROMPT = (
    "你是多智能体群聊平台的知识库总编。以下是用户勾选的若干会话的摘要（会话名+关键结论）。\n"
    "请综合输出：一、整体关注的主题领域；二、高频结论与共识；三、反复出现的分歧或问题；\n"
    "四、面向后续会话的建议。\n"
    "铁律：1. 绝不出现任何模型名称/品牌（用中性表述）；2. 总字数 400 字以内；\n"
    "3. 严格基于给定摘要，不要虚构。"
)


class KnowledgeError(Exception):
    """code ∈ {NOT_FOUND, DB_WRITE, LLM_*（与 classify_llm_error 一致）}"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ── 并发防护：每 key 一把非阻塞锁（单用户快速双击防重复生成）──
_locks_guard = Lock()
_kb_locks: dict[str, Lock] = {}


def acquire_kb_lock(key: str) -> bool:
    # D-2 修复：acquire 移进 _locks_guard 内——此前「取锁」与「acquire」之间有
    # 窗口：线程 A release 后锁被 pop，线程 B 拿着旧锁引用 acquire，线程 C 又
    # 创建新锁 acquire → 同 key 两线程同时进临界区（重复 LLM 调用扣费）。
    # acquire(blocking=False) 不阻塞，guard 内调用无死锁。
    with _locks_guard:
        lk = _kb_locks.get(key)
        if lk is None:
            lk = Lock()
            _kb_locks[key] = lk
        return lk.acquire(blocking=False)


def release_kb_lock(key: str) -> None:
    # L-5 修复：释放后若无人竞争则从字典移除，避免每个新勾选组合常驻一把锁。
    # D-2 修复：release/pop 同样进 _locks_guard（release 不阻塞）——与 acquire
    # 的「get-or-create + acquire」互斥，杜绝旧锁引用与新锁并存的竞态窗口。
    with _locks_guard:
        lk = _kb_locks.get(key)
        if lk is None:
            return
        lk.release()
        if not lk.locked():
            _kb_locks.pop(key, None)


# ── LLM 调用内核（测试打桩点）──

# C-3 修复：当前项目测试沿用 `_call_summarize_llm` 作为打桩点，
# 母项目实现为 `_call_deepseek`。保留别名保持兼容，测试可替换该全局名。
def _call_summarize_llm(messages: list[dict],
                        max_tokens: int = KB_SUMMARY_MAX_TOKENS) -> tuple:
    """别名 → _call_deepseek（测试打桩点兼容层）。"""
    return _call_deepseek(messages, max_tokens)


def _call_deepseek(messages: list[dict],
                   max_tokens: int = KB_SUMMARY_MAX_TOKENS) -> tuple:
    """直连 DeepSeek（openai SDK），带退避重试与错误分类。
    返回 (text, model, input_tokens, output_tokens)；失败抛 KnowledgeError。"""
    import openai

    # 2026-10-13（P1-11）：此前硬编码 "deepseek"——未配置该 Key 的交付副本上
    # 「勾选会话 → 总结」恒定失败（get_llm_config 不跨后端回落）。改为按
    # model_configs 顺序取**第一个有 Key 的**后端（与 groupchat_run 的
    # _run_todo_extract 选后端口径一致）；一个都没有才报错。
    llm, cfg, _backend_used = None, {}, ""
    try:
        from config.settings import load_model_configs
        for _c in load_model_configs():
            try:
                _llm = get_llm_config(_c["id"])
            except (ValueError, IndexError):
                continue
            _cfg = dict((_llm.get("config_list") or [{}])[0])
            if _cfg.get("api_key"):
                llm, cfg, _backend_used = _llm, _cfg, _c["id"]
                break
    except Exception as e:
        print(f"[knowledge] ⚠️ 可用后端枚举失败（回退 deepseek）: {str(e)[:100]}")
    if llm is None:
        # 回退原行为：仍按 deepseek 取配置，以保留既有的错误语义/提示
        try:
            llm = get_llm_config("deepseek")
            cfg = dict((llm.get("config_list") or [{}])[0])
            _backend_used = "deepseek"
        except (ValueError, IndexError) as e:
            raise KnowledgeError("LLM_401_AUTH", "尚未配置任何模型的 API Key") from e
    if not cfg.get("api_key"):
        raise KnowledgeError("LLM_401_AUTH", "尚未配置任何模型的 API Key")
    if _backend_used and _backend_used != "deepseek":
        print(f"[knowledge] 知识库总结使用后端: {_backend_used}（deepseek 不可用）")

    client = openai.OpenAI(
        api_key=cfg.get("api_key"),
        base_url=str(cfg.get("base_url")) if cfg.get("base_url") else None,
        timeout=_stream_timeout())
    model = cfg.get("model") or "deepseek-chat"
    try:
        last_err = None
        for attempt in range(4):  # 初始 + 重试 3 次
            try:
                r = client.chat.completions.create(
                    model=model, messages=messages,
                    max_tokens=max_tokens, temperature=KB_TEMPERATURE)
                text = (r.choices[0].message.content if r.choices else "") or ""
                usage = getattr(r, "usage", None)
                in_tok = (usage.prompt_tokens if usage and usage.prompt_tokens
                          else estimate_tokens("".join(str(m.get("content", "")) for m in messages)))
                out_tok = (usage.completion_tokens if usage and usage.completion_tokens
                           else estimate_tokens(text))
                return text, model, int(in_tok), int(out_tok)
            except Exception as e:
                last_err = e
                # 2026-10-13（P1-7）：最后一次失败不再 sleep（此前白等 8 秒才报错）
                if not is_retryable_error(e) or attempt >= 3:
                    break
                time.sleep(RETRY_BACKOFF[attempt] if attempt < len(RETRY_BACKOFF) else 8)
        raise KnowledgeError(classify_llm_error(last_err), str(last_err)[:150])
    finally:
        # 2026-10-06 复核：client 此前从不关闭（连接池等 GC 才回收）；与
        # chat_engine 两条直连路径同款 try/finally 关闭
        try:
            client.close()
        except Exception:
            pass


# ── 持久化与统计 ──

def _storage_model(model: str) -> str:
    """D3：kb_summaries.model 落库匿名。

    storage_name() 认的是 backend id（如 deepseek），而 KB 落库的是真实
    model 串（如 deepseek-chat）——直接 storage_name(model) 是 no-op，真名
    照样入库存留。这里先经 model_name（含 env 兜底）反查 backend id 再换算；
    反查失败退回 storage_name(model)。

    ⚠️ 反查必须受 anonymize_storage 开关约束：开关关（母平台）时直接原样
    返回，否则会把 deepseek-chat 改写成 deepseek，破坏母平台落库行为。
    """
    if not model:
        return model
    try:
        import features as _features
        if not _features.feature_on("anonymize_storage"):
            return model          # 母平台：原样（与 storage_name 的 fail-open 同款）
    except Exception:
        return model
    try:
        import os
        from config.settings import load_model_configs
        for c in load_model_configs():
            if (c.get("model_name") or "").lower() == model.lower():
                return storage_name(c["id"])
            env_model = os.getenv(f"{str(c['id']).upper()}_MODEL", "")
            if env_model and env_model.lower() == model.lower():
                return storage_name(c["id"])
    except Exception:
        pass
    return storage_name(model)


def _persist_done(scope: str, sid: str, summary: str, model: str,
                  in_tok: int, out_tok: int, source_count: int,
                  session_ids: str = "[]") -> None:
    """写入/覆盖一条完成态总结（保留首次 created_at）"""
    stored_model = _storage_model(model)  # D3：落库匿名（见 _storage_model）
    ok = sync_write(
        """INSERT INTO kb_summaries
           (scope, session_id, summary, model, input_tokens, output_tokens,
            status, error_code, source_count, session_ids, created_at, updated_at)
           VALUES (?,?,?,?,?,?,'done','',?,?,?,?)
           ON CONFLICT(scope, session_id) DO UPDATE SET
             summary=excluded.summary, model=excluded.model,
             input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,
             status='done', error_code='', source_count=excluded.source_count,
             session_ids=excluded.session_ids, updated_at=excluded.updated_at""",
        (scope, sid, summary, stored_model, in_tok, out_tok, source_count,
         session_ids, time.time(), time.time()))
    if not ok:
        raise KnowledgeError("DB_WRITE", "数据库写入失败")


def _persist_status(scope: str, sid: str, status: str, error_code: str = "") -> None:
    """更新状态行（running/failed）。失败态保留上一次的总结内容，便于回看。"""
    ok = sync_write(
        """INSERT INTO kb_summaries
           (scope, session_id, summary, model, input_tokens, output_tokens,
            status, error_code, source_count, created_at, updated_at)
           VALUES (?,?,'','',0,0,?,?,0,?,?)
           ON CONFLICT(scope, session_id) DO UPDATE SET
             status=excluded.status, error_code=excluded.error_code,
             updated_at=excluded.updated_at""",
        (scope, sid, status, error_code, time.time(), time.time()))
    if not ok:
        raise KnowledgeError("DB_WRITE", "数据库写入失败")


def _record_cost(sid: str, model: str, in_tok: int, out_tok: int,
                 prompt_chars: int, latency_ms: float,
                 success: bool = True, error_msg: str = "") -> None:
    """token 消耗与调用链路入账（async_write，监控数据可丢，失败不抛）。

    2026-10-06 待核闭环（成本表泄漏真名）：入账前经 _storage_model 换算——
    token_usage/llm_traces 的 model 列此前存真实 model 串（如 deepseek-chat），
    匿名化开启时与 kb_summaries 的落库口径不一致（后者已换算），成本表因此
    泄漏底层模型名。
    """
    try:
        model = _storage_model(model)  # N6 口径：与 kb_summaries 落库一致
        CostTracker(sid).record_tokens(KB_COST_AGENT, input_tokens=in_tok,
                                       output_tokens=out_tok, model=model)
        LLMTracer(sid).trace(agent_name=KB_COST_AGENT, model=model,
                             prompt_length=prompt_chars, temperature=KB_TEMPERATURE,
                             latency_ms=latency_ms,
                             status="success" if success else "error",
                             error_msg=error_msg[:200])
    except Exception:
        pass


def _payload_from_row(r: dict) -> dict:
    return {k: r.get(k) for k in ("status", "summary", "model", "input_tokens",
                                  "output_tokens", "error_code", "source_count",
                                  "session_ids", "created_at", "updated_at")}


def _valid_sids(sids: list) -> list:
    """去重 + 过滤非法格式 id（保持勾选顺序，格式不符的静默剔除）"""
    return [s for s in dict.fromkeys(sids or []) if isinstance(s, str) and _SID_RE.fullmatch(s)]


def selection_key(sids: list) -> str:
    """勾选组合的落库键：与勾选顺序无关，同一组合（含顺序颠倒）命中同一条记录"""
    return "sel-" + hashlib.sha1(",".join(sorted(set(sids))).encode()).hexdigest()


# 落库 key 的形状（selection_key 的产物）：sel- + sha1 hex。
# 客户端「知识库管理」按 key 删除/导出时需要形状校验，防把任意字符串带进 SQL 参数。
_KEY_RE = re.compile(r"sel-[0-9a-f]{40}")


def _valid_keys(keys: list) -> list:
    """去重 + 过滤非法形状的 key（与 _valid_sids 同款：不符的静默剔除）"""
    return [k for k in dict.fromkeys(keys or [])
            if isinstance(k, str) and _KEY_RE.fullmatch(k)]


def _existing_session_ids(valid: list) -> list:
    """过滤出仍存在（未删除）的会话 id（保序）。

    2026-10-06 复核：同一段「IN 查询 + 收集现有 id」此前在 get_selection_summary
    与 _export_rows 各持一份——生成/回读/导出是同一条组合键口径链，拼一份防漂移。
    """
    if not valid:
        return []
    placeholders = ",".join("?" * len(valid))
    rows = query(
        f"SELECT id FROM sessions WHERE status!='deleted' AND id IN ({placeholders})",
        tuple(valid))
    found = {r["id"] for r in rows}
    return [s_ for s_ in valid if s_ in found]


def delete_summaries(keys: list) -> int:
    """删除已生成的知识库条目（按落库 key，多选）。返回实际删除条数。

    这是用户可见业务数据的破坏性写：走 sync_write（写后立即可读），
    先查存在性再删——「删了 0 条」与「删除成功」必须区分（前端据此提示）。
    """
    valid = _valid_keys(keys)
    if not valid:
        raise KnowledgeError("NOT_FOUND", "未指定要删除的知识库条目")
    placeholders = ",".join("?" * len(valid))
    rows = query(
        f"SELECT session_id FROM kb_summaries "
        f"WHERE scope='selection' AND session_id IN ({placeholders})",
        tuple(valid))
    existing = [r["session_id"] for r in rows]
    if not existing:
        raise KnowledgeError("NOT_FOUND", "这些知识库条目不存在或已删除")
    ph2 = ",".join("?" * len(existing))
    if not sync_write(
            f"DELETE FROM kb_summaries WHERE scope='selection' AND session_id IN ({ph2})",
            tuple(existing)):
        raise KnowledgeError("DB_WRITE", "删除失败，请稍后重试")
    return len(existing)


# ── 对外入口 ──

def _deterministic_digest(sid: str, name: str, msg_count: int) -> str:
    """确定性摘要：会话名 + 消息数 + 头 2/尾 3 条消息样本（零 LLM 调用）"""
    head = query(
        "SELECT content FROM messages WHERE session_id=? ORDER BY timestamp LIMIT 2",
        (sid,))
    tail = query(
        "SELECT content FROM messages WHERE session_id=? ORDER BY timestamp DESC LIMIT 3",
        (sid,))
    lines = [f"会话「{sanitize_model_names(name or '未命名会话')}」共 {msg_count} 条消息"]
    seen = set()
    for r in list(head) + list(reversed(tail)):
        sample = sanitize_model_names((r.get("content") or "").strip())
        if not sample:
            continue
        sample = sample[:KB_SELECTION_DIGEST_MSG_CHARS]
        if sample in seen:
            continue
        seen.add(sample)
        lines.append(f"- {sample}")
    return "\n".join(lines)


def summarize_selected(sids: list, force: bool = False) -> dict:
    """把用户勾选的若干会话一起总结成一份知识库条目。
    同一勾选组合落同一条记录（键与勾选顺序无关），重复勾选可回看、可重新生成。
    第十一轮修复（P3-10）：非 force 且已有完成总结时直接回读（不重复消耗 LLM）。

    组合锁在此获取：锁 key 与落库 key 同源（DB 解析后的会话集合）——
    路由层此前用原始 sids 算 key，请求含无效/已删 id 时两 key 不一致，
    409 防重失效导致双重 LLM 调用（审计复核第二轮）。"""
    valid = _valid_sids(sids)
    if not valid:
        raise KnowledgeError("NOT_FOUND", "未勾选任何会话")
    if len(valid) > KB_SELECTION_MAX_SESSIONS:
        valid = valid[:KB_SELECTION_MAX_SESSIONS]

    placeholders = ",".join("?" * len(valid))
    session_rows = query(
        f"""SELECT s.id, s.name, s.created_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) as msg_count
            FROM sessions s WHERE s.status!='deleted' AND s.id IN ({placeholders})
            ORDER BY s.created_at DESC""",
        tuple(valid))
    if not session_rows:
        raise KnowledgeError("NOT_FOUND", "勾选的会话不存在或已删除")

    key = selection_key([r["id"] for r in session_rows])
    if not acquire_kb_lock(key):
        raise KnowledgeError("LOCKED", "总结生成中，请稍候")
    try:
        return _summarize_selected_locked(valid, session_rows, key, force)
    finally:
        release_kb_lock(key)


def _summarize_selected_locked(valid: list, session_rows: list, key: str,
                               force: bool = False) -> dict:
    """summarize_selected 的持锁主体（valid=格式合法的 sid，session_rows=DB 解析后的会话行）"""
    # 第十一轮修复（P3-10）：同组合已有完成总结且非强制 → 直接回读，不再烧一次 LLM
    #（前端轮询/重复提交曾重复消耗；「🔄 重新生成」走 force=True）
    if not force:
        _cur = get_summary("selection", key)
        if (_cur or {}).get("status") == "done":
            return _cur

    # 每个会话一条确定性摘要；空会话（无消息）跳过
    entries = []
    for r in session_rows:
        msg_count = r.get("msg_count") or 0
        if msg_count <= 0:
            continue
        entries.append({
            "name": sanitize_model_names(r.get("name") or "未命名会话"),
            "sid": r["id"],
            "msg_count": msg_count,
        })
    covered = len(entries)
    covered_ids = json.dumps([e["sid"] for e in entries], ensure_ascii=False)

    parts = []
    total_chars = 0
    for e in entries:
        digest = _deterministic_digest(e["sid"], e["name"], e["msg_count"])
        parts.append(digest)
        total_chars += len(digest)
        if total_chars > KB_SELECTION_MAX_CHARS:
            break

    if not parts:
        raise KnowledgeError("NOT_FOUND", "勾选的会话均没有消息，无法生成总结")

    user = (
        f"用户勾选了 {len(valid)} 个会话，以下为其中 {len(parts)} 个的摘要：\n\n"
        + "\n\n".join(parts))
    prompt = [
        {"role": "system", "content": SELECTION_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]

    _persist_status("selection", key, "running")
    t0 = time.time()
    try:
        # P0 修复（2026-11-29）：改走别名 _call_summarize_llm。
        # 此前直连 _call_deepseek，而测试桩替换的是别名（见 100-105 行）——
        # 桩对实际调用路径无拦截，test_knowledge 会真连 DeepSeek 外呼并超时，
        # 该文件自本行起后续用例（force 重生成/组合锁/删除联动）全部失效。
        text, model, in_tok, out_tok = _call_summarize_llm(prompt)
        latency_ms = (time.time() - t0) * 1000
        text = sanitize_model_names(text).strip()
        try:
            _persist_done("selection", key, text, model, in_tok, out_tok,
                          covered, session_ids=covered_ids)
        except KnowledgeError:
            # BUG 修复（用户审查）：DB_WRITE 失败不该丢弃已生成（已消耗 token）的
            # 总结——重试一次；仍失败才走下方 failed 处理，用户可重新生成
            _persist_done("selection", key, text, model, in_tok, out_tok,
                          covered, session_ids=covered_ids)
        _record_cost(key, model, in_tok, out_tok, len(user), latency_ms)
        # 2026-10-06 待核闭环：直返 payload 的 model 与落库同口径换算——
        # 此前返回真实 model 串，首屏显示与后续回读（已换算）不一致且泄漏真名
        return _payload_from_row({
            "status": "done", "summary": text, "model": _storage_model(model),
            "input_tokens": in_tok, "output_tokens": out_tok,
            "error_code": "", "source_count": covered,
            "session_ids": covered_ids,
            "created_at": time.time(), "updated_at": time.time(),
        })
    except KnowledgeError as e:
        latency_ms = (time.time() - t0) * 1000
        _persist_status("selection", key, "failed", error_code=e.code)
        # C-5：落库前脱敏——上游 LLM 错误可能回显账号标识/密钥片段
        _record_cost(key, "", 0, 0, 0, latency_ms, success=False,
                     error_msg=scrub_credentials(str(e))[:200])
        raise
    except Exception as e:
        # BUG 修复（用户审查）：非 KnowledgeError 异常此前不标记 failed →
        # 组合状态永久停留 running，前端一直显示"生成中"
        latency_ms = (time.time() - t0) * 1000
        _persist_status("selection", key, "failed", error_code="INTERNAL")
        _record_cost(key, "", 0, 0, 0, latency_ms, success=False,
                     error_msg=scrub_credentials(str(e))[:200])
        raise KnowledgeError("INTERNAL", f"总结生成失败: {scrub_credentials(str(e))[:120]}") from e


def get_selection_summary(sids: list) -> dict:
    """读该勾选组合已存总结；无行返回 none。
    组合键与 summarize_selected 同口径：先解析为真实存在的会话再计算——
    格式合法但已被删除的 id 不参与组键，保证「生成」与「回读」命中同一条记录。"""
    valid = _valid_sids(sids)
    if not valid:
        return {"status": "none", "summary": ""}
    existing = _existing_session_ids(valid)
    if not existing:
        return {"status": "none", "summary": ""}
    # 2026-11-29（MON-2 修复）：回读侧必须与生成侧同口径截断。
    # summarize_selected 在算组合键前会把 valid 截到 KB_SELECTION_MAX_SESSIONS(=60)，
    # 而此处此前不截断——勾选 >60 个会话时两侧集合大小不同，sha1 组合键必然不同，
    # 结果「生成成功但刷新后永远显示未生成」，且 summarize_selected 的
    # force=False 回读短路一并失效，重复提交会再次烧 LLM。
    existing = existing[:KB_SELECTION_MAX_SESSIONS]
    return get_summary("selection", selection_key(existing))


def get_summary(scope: str, sid: str = "") -> dict:
    """读已存总结；无行返回 none"""
    rows = query(
        "SELECT * FROM kb_summaries WHERE scope=? AND session_id=?",
        (scope, sid))
    if not rows:
        return {"status": "none", "summary": ""}
    return _payload_from_row(rows[0])


def list_summaries(limit: int = 50) -> list[dict]:
    """N24：列出已生成的知识库总结（供「发起讨论时注入」的选择器）。

    只读、零 LLM、同步——可安全地在路由层直接调用。每条附带 `title`
    （由覆盖的会话名拼成），前端下拉不该只显示一串 sha1。
    """
    try:
        rows = query("SELECT * FROM kb_summaries WHERE scope='selection' AND status='done' "
                     "ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),))
    except Exception as e:
        # 清单 2.2：查询失败 ≠ 「暂无总结」——KnowledgeError 经路由 _to_http → 503
        raise KnowledgeError("DB_READ", f"知识库存储暂不可用: {str(e)[:80]}")
    out = []
    all_sids: set = set()
    for r in rows:
        d = dict(r)
        # 清单 1.4/2.2：解析失败记日志；导出消费方要求 list，非 list 收敛为空
        sids = parse_json_field(d.get("session_ids") or "[]", [],
                                source="kb_summaries.session_ids")
        if not isinstance(sids, list):
            sids = []
        d["session_ids"] = sids
        all_sids.update(s for s in sids if isinstance(s, str))
        out.append(d)
    # 2026-10-06 复核：会话名解析合并为一次 IN 查询（原每条总结各查一次，N+1）
    names_map = _resolve_session_names(all_sids)
    for d in out:
        names = [names_map[s] for s in d["session_ids"] if s in names_map]
        if names:
            head = "、".join(names[:2])
            d["title"] = head + (f" 等 {len(names)} 个会话" if len(names) > 2 else "")
        else:
            d["title"] = f"知识库总结（{d.get('source_count') or len(d['session_ids'])} 条）"
    return out


# ── 导出 ──

def _fmt_time(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "未知时间"


def _export_rows(sids: list = None, keys: list = None) -> list:
    """取要导出的知识库条目（scope='selection' 且 done）；sids/keys 均为空导出全部。
    指定 sids 时按「生成」同口径解析组合键（含无效/已删 id 时按有效子集）；
    指定 keys 时直接按落库 key 精确取数（客户端「知识库管理」多选导出用）。"""
    if keys:
        valid_keys = _valid_keys(keys)
        if not valid_keys:
            raise KnowledgeError("NOT_FOUND", "未指定有效的知识库条目")
        ph = ",".join("?" * len(valid_keys))
        data = query(
            f"SELECT * FROM kb_summaries WHERE scope='selection' AND status='done' "
            f"AND session_id IN ({ph})",
            tuple(valid_keys))
        if not data:
            raise KnowledgeError("NOT_FOUND", "所选知识库条目不存在或未生成完成")
        # 导出顺序与列表页一致：新的在前
        return sorted(data, key=lambda r: -(r.get("created_at") or 0))
    if sids:
        valid = _valid_sids(sids)
        if not valid:
            raise KnowledgeError("NOT_FOUND", "未指定有效会话")
        existing = _existing_session_ids(valid)
        if not existing:
            raise KnowledgeError("NOT_FOUND", "会话不存在或已删除")
        data = query(
            "SELECT * FROM kb_summaries WHERE scope='selection' AND session_id=? AND status='done'",
            (selection_key(existing),))
        if not data:
            raise KnowledgeError("NOT_FOUND", "该组合还没有生成总结")
    else:
        data = query(
            "SELECT * FROM kb_summaries WHERE scope='selection' AND status='done' "
            "ORDER BY created_at DESC")
        if not data:
            raise KnowledgeError("NOT_FOUND", "暂无已生成的知识库总结")
    return data


def _resolve_session_names(sids: set) -> dict:
    """id → 会话名（含已删除会话，保留历史名称）"""
    if not sids:
        return {}
    placeholders = ",".join("?" * len(sids))
    rows = query(f"SELECT id, name FROM sessions WHERE id IN ({placeholders})",
                 tuple(sids))
    return {r["id"]: (r["name"] or r["id"][:8]) for r in rows}


def _export_markdown(rows: list, names: dict, label: str) -> str:
    lines = ["# 知识库总结", "", f"导出时间：{label}", ""]
    for i, r in enumerate(rows):
        # 清单 1.4/2.2：解析失败记日志 + 类型收敛（导出消费方要求 list）
        sids = parse_json_field(r.get("session_ids") or "[]", [],
                                source="kb_summaries.session_ids(导出md)")
        if not isinstance(sids, list):
            sids = []
        # 2026-11-29（MON-4 修复）：此前 md 导出把会话名与总结正文原样拼入，
        # 而同一导出面的 session_export 早已做 _md_escape_heading/_md_escape_body
        # 转义 —— 此处是漏网路径。会话名用户可控（建会话时可填任意文本），
        # 总结正文来自 LLM（其输入采样自真实消息内容），含 <img onerror> 时
        # 导出文件在浏览器/编辑器预览中会按 HTML 执行。
        # 与 session_export 同口径：标题折叠换行+去前导 # +转义尖括号；正文只中和 <。
        _covered_raw = "、".join(names.get(s, s[:8]) for s in sids) or "—"
        covered = (_covered_raw.replace("\r", " ").replace("\n", " ")
                   .lstrip("#").strip().replace("<", "&lt;").replace(">", "&gt;"))
        lines += [
            f"## 条目 {i + 1}（覆盖 {len(sids)} 个会话：{covered}）",
            f"生成于 {_fmt_time(r.get('created_at'))} · 模型 {r.get('model') or '未知'}"
            f" · 输入 {r.get('input_tokens') or 0} / 输出 {r.get('output_tokens') or 0} tokens",
            "",
            (r.get("summary") or "").strip().replace("<", "&lt;"),
            "",
            "---",
            "",
        ]
    return "\n".join(lines)


def _export_docx(rows: list, names: dict, label: str) -> bytes:
    """导出为 Word 文档（requirements 已有 python-docx）"""
    import io
    from docx import Document

    doc = Document()
    doc.add_heading("知识库总结", level=0)
    doc.add_paragraph(f"导出时间：{label}")
    for i, r in enumerate(rows):
        # 清单 1.4/2.2：同上
        sids = parse_json_field(r.get("session_ids") or "[]", [],
                                source="kb_summaries.session_ids(导出docx)")
        if not isinstance(sids, list):
            sids = []
        # 2026-10-06 待核闭环：covered 为会话名（用户可控）——python-docx 自带
        # XML 实体转义，但 XML 非法控制字符（\x00 等）会令保存抛错，与下方
        # 正文同过 _escape_xml
        covered = _escape_xml("、".join(names.get(s, s[:8]) for s in sids) or "—")
        doc.add_heading(f"条目 {i + 1}（覆盖 {len(sids)} 个会话：{covered}）", level=1)
        doc.add_paragraph(
            f"生成于 {_fmt_time(r.get('created_at'))} · 模型 {r.get('model') or '未知'}"
            f" · 输入 {r.get('input_tokens') or 0} / 输出 {r.get('output_tokens') or 0} tokens")
        doc.add_paragraph(_escape_xml((r.get("summary") or "").strip()))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_knowledge(sids: list = None, fmt: str = "docx", keys: list = None) -> tuple:
    """导出知识库条目，返回 (content, media_type, ext)；无内容抛 KnowledgeError。
    fmt: 'md'（Markdown）| 'docx'（Word）；sids/keys 二选一，均为空导出全部。"""
    rows = _export_rows(sids, keys)
    all_sids = set()
    for r in rows:
        # 2026-10-06 复核：改用 parse_json_field——原 json.loads + 静默 except
        # 会把损坏行当空列表（导出标题少会话且无任何痕迹）；本函数解析失败
        # 会留痕并收敛为空列表（与 list_summaries 同口径）
        _sids_ex = parse_json_field(r.get("session_ids") or "[]", [],
                                    source="kb_summaries.session_ids(导出)")
        if isinstance(_sids_ex, list):
            all_sids.update(x for x in _sids_ex if isinstance(x, str))
    names = _resolve_session_names(all_sids)
    label = _fmt_time(time.time())
    if fmt == "md":
        return _export_markdown(rows, names, label), "text/markdown; charset=utf-8", "md"
    if fmt == "docx":
        return (_export_docx(rows, names, label),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "docx")
    raise KnowledgeError("NOT_FOUND", f"不支持的导出格式: {fmt}")
