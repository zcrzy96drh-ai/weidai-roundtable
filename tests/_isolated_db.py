#!/usr/bin/env python3
"""
测试隔离库公共 helper（清单 1.8）——import 本模块的副作用即完成隔离：

  1. MONITOR_DB_PATH 指向进程级临时库（必须在 import 任何项目模块**之前**——
     monitor/db.py 在导入时解析路径，且模块级 init_db() 立即打开库）
  2. APP_DATA_DIR 指向进程级临时目录（2026-10-13 修复 P1-66）——隔离监控库之外
     的运行时数据目录，避免测试改写生产 data/。
  3. tempfile.mkdtemp 直通包装 + atexit 清理（2026-10-13 修复 P1-69）——全仓测试
     有 57 处 mkdtemp 但只有 1 处 rmtree，实测 TMPDIR 残留 8000+ 个临时目录
     （部分含 0600 私钥 PEM，被 SIGKILL 即永久留盘）。此处统一登记并在退出时回收。
  4. assert_isolated() 回归守卫：隔离失效立即抛错，防止「守卫只存在于 1 个文件」
     被复制时漏配

用法（测试文件头部，sys.path 设置之后、一切项目 import 之前）：

    sys.path.insert(0, str(Path(__file__).parent))   # 保证本模块可 import
    import _isolated_db  # noqa: F401
"""
import atexit
import os
import shutil
import tempfile
from pathlib import Path


def _rmtree_quiet(path) -> None:
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


# ── 1) 监控库隔离 ──
_TEST_DB_DIR = tempfile.mkdtemp(prefix="cap_test_db_")
os.environ["MONITOR_DB_PATH"] = str(Path(_TEST_DB_DIR) / "monitor_data.db")
atexit.register(_rmtree_quiet, _TEST_DB_DIR)

# ── 2) 授权数据目录隔离（P1-66）──
# setdefault：测试若显式指定 APP_DATA_DIR（如 verify_data 试跑用例）不覆盖它。
# ⚠️ 测试不得 `del os.environ["APP_DATA_DIR"]`——那会把隔离环境删掉、回落到生产
# data/；需要还原时用 restore_app_data_dir()。
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="cap_test_data_")
os.environ.setdefault("APP_DATA_DIR", _TEST_DATA_DIR)
atexit.register(_rmtree_quiet, _TEST_DATA_DIR)

# ── 2b) 上传目录隔离（P2-5，2026-12-17）──
# 此前 state.UPLOAD_DIR 硬编码项目根：测试进程内上传会真实写进生产
# <root>/uploads/<test-sid>/，失败/被 kill 时留下孤儿目录。
_TEST_UPLOAD_DIR = tempfile.mkdtemp(prefix="cap_test_uploads_")
os.environ.setdefault("UPLOAD_DIR", _TEST_UPLOAD_DIR)
atexit.register(_rmtree_quiet, _TEST_UPLOAD_DIR)


# ── 3) mkdtemp 统一回收（P1-69）──
_ORIG_MKDTEMP = tempfile.mkdtemp
_CREATED_TMPDIRS: list[str] = []


def _tracked_mkdtemp(*args, **kwargs):
    d = _ORIG_MKDTEMP(*args, **kwargs)
    _CREATED_TMPDIRS.append(d)
    return d


def _cleanup_created() -> None:
    for d in _CREATED_TMPDIRS:
        _rmtree_quiet(d)
    _CREATED_TMPDIRS.clear()


tempfile.mkdtemp = _tracked_mkdtemp          # 全仓 57 处调用点自动纳入回收
atexit.register(_cleanup_created)

# 2026-10-03：机器代理免疫——httpx 经 urllib.getproxies() 读 **macOS 系统级代理**；
# 系统代理开着但后端不可用时（实测 127.0.0.1:7897 不服务普通流量），测试里的
# 本地 mock（路由 mock 上游 / e2e 的 license 桩）全被代理吞掉 → 假红。
# 回环地址一律豁免；显式设置过 NO_PROXY 的环境以环境为准（setdefault）。
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")


def restore_app_data_dir() -> None:
    """把 APP_DATA_DIR 恢复到本 helper 的临时目录。

    供「临时改写 → 还原」的测试使用，替代 `del os.environ["APP_DATA_DIR"]`
    （后者会删掉隔离基线、让后续代码写进生产 data/）。
    """
    os.environ["APP_DATA_DIR"] = _TEST_DATA_DIR


def assert_isolated() -> None:
    """回归守卫：确认 monitor.db 与授权数据目录都落在临时目录，不是生产路径。

    2026-10-06 待办闭环：改显式 raise——原 assert 在 `python -O` 下被剥离，
    守卫静默失效（生产库污染回归正是靠这个守卫兜的）。
    2026-10-13：补 APP_DATA_DIR 校验（P1-66）。
    """
    from monitor.db import DB_PATH
    if "cap_test_db_" not in str(DB_PATH):
        raise RuntimeError(
            f"测试库未隔离！DB_PATH={DB_PATH}"
            f"（_isolated_db 必须在所有项目 import 之前导入）")
    app_data = (os.getenv("APP_DATA_DIR") or "").strip()
    if "cap_test_data_" not in app_data and "verify_data" not in app_data:
        raise RuntimeError(
            f"测试授权数据目录未隔离！APP_DATA_DIR={app_data or '<未设置>'}"
            f"（会被写进生产 data/——改用 restore_app_data_dir()）")
    # P2-5（2026-12-17）：上传目录隔离守卫（同 APP_DATA_DIR 口径）。
    from state import UPLOAD_DIR
    if "cap_test_uploads_" not in str(UPLOAD_DIR):
        raise RuntimeError(
            f"测试上传目录未隔离！UPLOAD_DIR={UPLOAD_DIR}"
            f"（会被写进生产 uploads/——_isolated_db 必须在项目 import 之前导入）")
