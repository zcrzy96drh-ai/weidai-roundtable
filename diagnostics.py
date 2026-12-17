"""
诊断包导出（N3）—— 一键打包 logs + DB 快照 + 脱敏配置为 zip

场景：出问题时用户要手动翻 logs/、描述环境、贴配置给开发看。此处一次性打包成
一个文件。

产物结构：
    meta.json          版本 / 生成时间 / 环境摘要 / 各表行数
    logs/*.log         最近若干日志（按 mtime 倒序，限文件数与总量）
    monitor_data.db    SQLite 一致性快照（backup API，避开 WAL 撕裂）
    config/env.masked  .env 脱敏副本

⚠️ 脱敏是硬要求，否则等于把密钥打包送人：
  - .env 中键名含 KEY/TOKEN/SECRET/PASSWORD 的值 → 只留前 4 字符与长度
  - DB 快照的 model_configs.api_key 列 → 整列改写为掩码（改的是**副本**）
  - 快照走 sqlite3 backup API 而非文件复制（WAL 模式下直接复制会撕裂）
  - 掩码之后 VACUUM：UPDATE 不清零旧单元格，明文可能残留在空闲页
  - **按内容**再扫一遍（redact.scrub_credentials）：厂商错误会把账号标识 /
    AccessKey 回显进 alerts.detail / llm_traces.error_msg / anomaly_log.detail，
    以及 logs/*.log —— 列名掩码扫不到这些，只能按正文模式匹配

纯只读（除了写临时目录），可安全放进 asyncio.to_thread。
"""
import io
import json
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

from monitor.db import DB_PATH
# 出口兜底：厂商错误与历史日志里会带账号标识/AccessKey（见 redact.py 顶部样本）
from redact import scrub_credentials
from config.constants import VERSION

PROJECT_DIR = Path(__file__).parent
LOG_DIR = PROJECT_DIR / "logs"
ENV_PATH = PROJECT_DIR / ".env"

MAX_LOG_FILES = 10            # 最多打包几个日志文件
MAX_LOG_BYTES = 5 * 1024 * 1024   # 日志总量上限 5MB
MAX_DB_BYTES = 200 * 1024 * 1024  # DB 超此大小则跳过（避免产出畸大包）

# 键名含这些词即视为密文（.env 与 JSON 通用）
SECRET_KEY_RE = re.compile(r"key|token|secret|password|passwd|pwd|credential", re.I)


def _mask(value: str) -> str:
    """密钥掩码：留前 4 字符 + 长度，够辨认是哪一个、不足以复用。"""
    v = value or ""
    if not v:
        return ""
    if len(v) <= 8:
        return "***"
    return f"{v[:4]}***（共 {len(v)} 字符）"


def mask_env_text(text: str) -> str:
    """逐行脱敏 .env：键名命中 SECRET_KEY_RE 的值被掩码，其余行按内容兜底扫描。

    清单 1.2 实测的两条泄露路径，旧正则都拦不住：
      - `export OPENAI_API_KEY=sk-…`（export/set 前缀使行首正则不匹配）→ 现在识别前缀
      - `BUILT_IN_MODELS=[{"api_key":"sk-live-…"}]`（键名不含关键词）→ 现在对**值**
        再过 scrub_credentials() 兜底（与 :143 解析失败分支同一范式）
    """
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"^(\s*(?:export\s+|set\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$", line)
        if m:
            prefix, name, eq, raw = m.groups()
            # 保留值两侧引号形式，便于确认配置写法正确
            val = raw.strip()
            quote = ""
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                quote, val = val[0], val[1:-1]
            if SECRET_KEY_RE.search(name):
                val = _mask(val)
            else:
                val = scrub_credentials(val)   # 键名不敏感不代表值干净（JSON 配置列）
            out.append(f"{prefix}{name}{eq}{quote}{val}{quote}")
        else:
            out.append(scrub_credentials(line))  # 注释/空行也兜底（注释里可能贴过 key）
    return "\n".join(out)


# 可能回显上游原文的**文本**列：按列名掩码覆盖不到，只能按内容扫
_SCRUB_TEXT_COLUMNS = (
    ("alerts", "detail"),
    ("llm_traces", "error_msg"),
    ("anomaly_log", "detail"),
    # 2026-10-13（P1-51）：safety_log 存的是敏感内容片段——写入侧掩码失配
    # （P0-5：变形词口令零替换）时这里是明文口令的最后一道出口，必须一并扫描。
    ("safety_log", "content_snippet"),
)


def _mask_password_snippets(val: str) -> str:
    """2026-10-13（P1-51）：对 safety_log 片段额外套一遍写侧的「口令掩码」。

    `scrub_credentials` 只认 sk-/ak-/org- 这类凭据 token，不认「passw0rd: 明文」
    这种标签式口令——而诊断包里外发的正是这类片段（P0-5 修复前落库的历史行）。
    复用 monitor.safety_guard 的模式与掩码逻辑，把历史行也一并掩掉（纵深防御，
    写侧已按 P0-5 修好）。导入失败时原样返回（不阻断诊断包生成）。
    """
    try:
        from monitor.safety_guard import _SENSITIVE_PATTERNS, _mask_snippet
    except Exception:
        return val
    out = val or ""
    for pattern, _level, _label, need, kind in _SENSITIVE_PATTERNS:
        if kind != "password":
            continue
        if need and need not in out:
            continue
        pos = 0
        # 逐处掩码（每轮至少前进 2 字符：掩码保留前 2 字符，不会回到同一命中）
        while pos < len(out):
            m = pattern.search(out, pos)
            if not m:
                break
            out = _mask_snippet(out, kind, hit_span=(m.start(), m.end()))
            pos = m.start() + 2
    return out


def _scrub_text_columns(conn) -> int:
    """对快照副本里可能含上游原文的文本列做一遍凭据脱敏，返回改写行数。

    只动**副本**；旧库缺表或列名对不上时跳过，不影响诊断包可用。
    """
    changed = 0
    for table, col in _SCRUB_TEXT_COLUMNS:
        try:
            cur = conn.execute(
                f"SELECT rowid, {col} FROM {table} "
                f"WHERE {col} IS NOT NULL AND {col}!=''")
        except sqlite3.Error:
            continue
        # 2026-10-06 复核：流式分批读取（原 fetchall 把 audit_log 等大表整列载入
        # 内存，诊断包生成时内存随库增长）；改写值先收集、游标用尽后再统一
        # UPDATE——避免「边扫边改」的访问语义问题。内存 = 批次 + 实际命中数。
        pending = []
        try:
            while True:
                batch = cur.fetchmany(1000)
                if not batch:
                    break
                for rowid, val in batch:
                    new = scrub_credentials(val)
                    # 2026-10-13（P1-51）：safety_log 片段还要过标签式口令掩码
                    if table == "safety_log":
                        new = _mask_password_snippets(new)
                    if new != val:
                        pending.append((new, rowid))
        finally:
            cur.close()
        for new, rowid in pending:
            conn.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (new, rowid))
            changed += 1
    return changed


def _snapshot_db(dst: Path) -> dict:
    """用 sqlite3 backup API 生成一致性快照，并在**副本**上抹掉密钥列与错误文本里的凭据。"""
    info = {"included": False, "bytes": 0, "masked_api_keys": 0, "mask_failed": []}
    try:
        if DB_PATH.stat().st_size > MAX_DB_BYTES:
            info["skipped_reason"] = f"DB 超过 {MAX_DB_BYTES // 1024 // 1024}MB，未打包"
            return info
    except OSError as e:
        info["skipped_reason"] = f"无法读取 DB: {e}"
        return info

    # 2026-10-06 审查修复：打开/备份失败此前直接冒泡 → 诊断包导出端点整体 503
    # （「出问题贴日志」场景恰恰是高概率伴随 DB 忙碌/损坏）。现降级为跳过 DB 段，
    # 日志与配置照常打包，收包人从 skipped_reason 明确知道 DB 缺失及原因。
    try:
        src = sqlite3.connect(str(DB_PATH))
    except sqlite3.Error as e:
        info["skipped_reason"] = f"无法打开 DB: {e}"
        print(f"[diagnostics] ⚠️ 数据库快照跳过（打开失败）: {e}")
        return info
    try:
        out = sqlite3.connect(str(dst))
        try:
            try:
                src.backup(out)
            except sqlite3.Error as e:
                info["skipped_reason"] = f"快照失败（DB 忙碌或损坏）: {e}"
                print(f"[diagnostics] ⚠️ 数据库快照跳过（backup 失败）: {e}")
                return info
            # 脱敏在副本上做，绝不触碰生产库
            try:
                cur = out.execute(
                    "UPDATE model_configs SET api_key=? "
                    "WHERE api_key IS NOT NULL AND api_key!=''", ("***",))
                info["masked_api_keys"] = cur.rowcount
            except sqlite3.Error as e:
                # 清单 1.7：脱敏失败必须可见——否则收包人无法区分「已脱敏」与「脱敏失败」
                info["mask_failed"].append(f"model_configs.api_key: {e}")
                print(f"[diagnostics] ⚠️ 脱敏失败 model_configs.api_key: {e}")
            # ⚠️ 上面只按**列**掩码配置里的密钥。厂商错误会把账号标识/AccessKey
            # 回显进**文本**里（实测 alerts.detail 带 org-…<ak-…>），列掩码扫不到
            info["scrubbed_text_rows"] = _scrub_text_columns(out)
            out.commit()
            # 上面全是 UPDATE，而 SQLite 不会清零被覆盖的旧单元格——明文可能残留在
            # 空闲页里（列掩码≠文件里没有）。诊断包的全部意义就是「可以发给别人」，
            # 故重建文件确定性地抹掉。VACUUM 不能在事务内跑，必须先 commit。
            try:
                out.execute("VACUUM")
            except sqlite3.Error as e:
                # VACUUM 失败 = 被覆盖的明文可能残留在空闲页，必须让收包人知道
                info["mask_failed"].append(f"VACUUM: {e}")
                print(f"[diagnostics] ⚠️ VACUUM 失败（快照可能残留已覆盖明文）: {e}")
            if not info["mask_failed"]:
                info.pop("mask_failed")   # 全成功时不留噪声字段
        finally:
            out.close()
    finally:
        src.close()

    info["included"] = True
    info["bytes"] = dst.stat().st_size
    return info


def _collect_logs() -> list:
    """按 mtime 倒序取最近日志，受文件数与总量双重限制。"""
    picked = []
    if not LOG_DIR.is_dir():
        return picked
    total = 0
    try:
        files = sorted((p for p in LOG_DIR.iterdir() if p.is_file()),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return picked
    for p in files[:MAX_LOG_FILES]:
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if total + size > MAX_LOG_BYTES:
            break
        total += size
        picked.append((p, size))
    return picked


def _db_row_counts(db_path=None) -> dict:
    """各表行数，供 meta.json 快速判断数据是否异常（读失败记为 -1）。

    2026-10-13（P1-52）：默认参数改为「调用方传入的库」——此前写死生产库 DB_PATH，
    与同包里其余数据源（DB 快照）口径不一致：并发写入时行数与包内快照对不上，
    排查时容易误判为「数据丢了」。传 None 时仍回落生产库（兼容旧调用）。
    """
    counts = {}
    _path = DB_PATH if db_path is None else db_path
    try:
        conn = sqlite3.connect(str(_path))
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            for t in tables:
                try:
                    # 2026-10-06 待核结论：来源为本库 sqlite_master（不可由外部注入）
                    # ——判定非可控；仍补标识符转义（双引号加倍），防历史/异常库中
                    # 带引号的表名破坏查询（零成本硬化）
                    _tq = str(t).replace('"', '""')
                    counts[t] = conn.execute(
                        f'SELECT COUNT(*) FROM "{_tq}"').fetchone()[0]
                except sqlite3.Error:
                    counts[t] = -1
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return counts


def _runtime_summary() -> dict:
    """环境摘要 —— 排查环境相关问题时最有用的几项。"""
    import platform
    summary = {
        "platform_version": VERSION,
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }
    try:
        from autogen_adapter import detect_version
        summary["autogen"] = detect_version()
    except Exception as e:
        summary["autogen"] = f"检测失败: {str(e)[:80]}"
    return summary


def _add_text(zf: zipfile.ZipFile, name: str, text: str) -> None:
    zf.writestr(name, text.encode("utf-8"))


#: 2026-10-13（P1-52）：快照临时目录前缀——崩溃/被 SIGKILL 时 finally 不会执行，
#: 未脱敏的全库副本会永久留在 TMPDIR（含明文密钥与全部对话）。每次生成前清理
#: 6 小时前的同前缀残留（不动正在并发生成的目录）。
_SNAPSHOT_TMP_PREFIX = "diag_"
_SNAPSHOT_STALE_SECONDS = 6 * 3600


def _cleanup_stale_snapshot_dirs() -> None:
    """清理上次进程遗留的诊断快照临时目录（尽力而为，失败不抛）。

    只删「确属本模块产物」的目录：含 monitor_data.db（快照写了一半）或空目录
    （还没写到快照就崩了）。同名前缀的其它目录一律不动，避免误删他人在用数据。
    """
    try:
        root = Path(tempfile.gettempdir())
        cutoff = time.time() - _SNAPSHOT_STALE_SECONDS
        for p in root.glob(f"{_SNAPSHOT_TMP_PREFIX}*"):
            try:
                if not p.is_dir() or p.stat().st_mtime > cutoff:
                    continue
                _ours = (p / "monitor_data.db").exists() or not any(p.iterdir())
                if not _ours:
                    continue
                shutil.rmtree(p, ignore_errors=True)
                print(f"[diagnostics] 已清理残留快照临时目录: {p.name}")
            except OSError:
                continue
    except Exception as e:
        print(f"[diagnostics] ⚠️ 清理残留快照目录失败（已忽略）: {str(e)[:120]}")


def build_diagnostics_package() -> tuple:
    """生成诊断包，返回 (zip 字节, 文件名主干)。

    产物内部不含任何明文密钥（日志 / .env / DB 快照均已脱敏），
    但**包含业务数据**（messages 对话全文、safety_log 片段）——见 meta.data_scope。
    """
    # 2026-10-13（P1-52）：先清残留，再建本轮临时目录（崩溃残留不会越积越多）
    _cleanup_stale_snapshot_dirs()
    tmpdir = Path(tempfile.mkdtemp(prefix=_SNAPSHOT_TMP_PREFIX))
    try:
        meta = _runtime_summary()
        # 2026-10-13（P1-51）：诊断包含业务数据（真实对话全文）——在 meta 里显式声明，
        # 供前端导出前二次确认；与 G2 的「日志开关默认关」口径不矛盾（那是自动上报，
        # 这里是管理员主动导出），但必须让收包/发包双方都知情。
        meta["data_scope"] = {
            "contains_business_data": True,
            "note": "诊断包含业务数据（对话全文 / 安全审计片段），仅限本机排查，"
                    "请勿转发给无关人员或上传公共渠道",
        }
        db_zip_name = "monitor_data.db"

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # 1) 日志
            # logs/ 是 stdout 捕获，而全项目用 print 当日志、无统一收口点——
            # 故不逐个 print 站点改，而在**出口按内容**兜底（对历史日志同样有效）。
            logs = _collect_logs()
            scrubbed_logs = 0
            for p, _size in logs:
                try:
                    raw_log = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                clean_log = scrub_credentials(raw_log)
                if clean_log != raw_log:
                    scrubbed_logs += 1
                _add_text(zf, f"logs/{p.name}", clean_log)
            meta["logs"] = {
                "count": len(logs),
                "files": [p.name for p, _ in logs],
                "scrubbed_files": scrubbed_logs,
                "note": f"按时间倒序最多 {MAX_LOG_FILES} 个，总量上限 "
                        f"{MAX_LOG_BYTES // 1024 // 1024}MB；内容已过凭据脱敏",
            }

            # 2) DB 一致性快照（副本上脱敏）
            snap = tmpdir / "monitor_data.db"
            meta["database"] = _snapshot_db(snap)
            if meta["database"].get("included") and snap.exists():
                zf.write(snap, arcname=db_zip_name)
            # 2026-10-13（P1-52）：行数改读**快照**——读生产库会与包内数据口径不一致
            # （并发写入时行数对不上，排查者会误判「包内数据缺失」）。快照未生成时回落生产库。
            meta["database"]["row_counts"] = _db_row_counts(
                snap if meta["database"].get("included") and snap.exists() else None)

            # 3) .env 脱敏副本
            if ENV_PATH.is_file():
                try:
                    raw = ENV_PATH.read_text(encoding="utf-8", errors="replace")
                    _add_text(zf, "config/env.masked", mask_env_text(raw))
                    meta["env"] = {"included": True, "path": "config/env.masked",
                                   "note": "密钥类键值已掩码"}
                except OSError as e:
                    meta["env"] = {"included": False, "error": str(e)[:120]}
            else:
                meta["env"] = {"included": False, "error": ".env 不存在"}

            mask_failed = (meta.get("database") or {}).get("mask_failed") or []
            if mask_failed:
                # 清单 1.7：脱敏链任一环节失败都如实声明，不再假称「均已脱敏」
                meta["notice"] = (
                    "⚠️ 本诊断包的数据库脱敏链存在失败项，快照可能仍含明文密钥："
                    + "；".join(mask_failed)
                    + "。请勿直接外发，请先联系开发处理。")
            else:
                # 2026-10-13（P1-51）：密钥已掩 ≠ 可以随便发——业务数据（对话全文）
                # 本身也在包里，notice 与 meta.data_scope 两处一致声明。
                meta["notice"] = ("本包含日志、数据库快照与配置；密钥类字段均已脱敏，"
                                  "但**包含业务数据（对话全文）**，请勿转发给无关人员。"
                                  "数据库快照为一致性副本，可直接用 SQLite 工具打开。")
            zf.writestr("meta.json",
                        json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))

        stem = f"诊断包_{time.strftime('%Y%m%d_%H%M%S', time.localtime())}"
        return buf.getvalue(), stem
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
