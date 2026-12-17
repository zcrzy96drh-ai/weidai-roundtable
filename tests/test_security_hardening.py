#!/usr/bin/env python3
"""
安全加固回归测试（2026-11-12 段 B）

覆盖本轮安全修复：
  P2-S7  CSP 响应头（四页面）
  P1-S3  file_view_page 错误页 e.detail 转义
  P2-S1  admin 令牌失败限流（20/60s → 第 21 次 429）

运行: venv/bin/python3 tests/test_security_hardening.py
"""
import sys
import uuid
from pathlib import Path

PROJECT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_DIR))
sys.path.insert(0, str(Path(__file__).parent))

# 技术债（同 test_routes_smoke）：测试必须跑在进程级临时库上，隔离生产库。
import _isolated_db  # noqa: F401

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


def _client():
    import server as srv
    from fastapi.testclient import TestClient
    return TestClient(srv.app, client=("127.0.0.1", 51234))


def test_csp_header():
    """P2-S7：四个页面响应带 CSP 头，且收紧 object/base-uri/frame-ancestors。"""
    _isolated_db.assert_isolated()
    client = _client()
    for p in ("/", "/dashboard", "/admin", "/kb"):
        r = client.get(p)
        csp = (r.headers.get("content-security-policy") or "").lower()
        check(f"CSP 头存在且收紧 object-src {p}",
              r.status_code == 200 and "object-src 'none'" in csp
              and "base-uri 'self'" in csp and "frame-ancestors 'self'" in csp,
              f"got {r.status_code} csp={csp[:80]}")


def test_file_view_escape():
    """P1-S3：file_view_page 错误页对 e.detail 转义（构造含 <script> 的 DB 错误）。"""
    _isolated_db.assert_isolated()
    import routers.files as files_mod
    from fastapi import HTTPException
    client = _client()
    orig = files_mod._load_file_row

    def _boom(file_id):
        raise HTTPException(503, "<script>alert('xss')</script>")

    files_mod._load_file_row = _boom
    try:
        r = client.get("/files/deadbeef/view")
        check("错误页转义 e.detail（不出现原始 <script>）",
              r.status_code == 503 and "&lt;script&gt;" in r.text
              and "<script>alert" not in r.text,
              r.text[:200])
    finally:
        files_mod._load_file_row = orig


def test_admin_fail_throttle():
    """P2-S1：admin 令牌失败 20 次内 401，第 21 次起 429（1 分钟窗口）。"""
    _isolated_db.assert_isolated()
    import auth as auth_mod
    client = _client()
    orig_token = auth_mod.ADMIN_TOKEN
    orig_enabled = auth_mod.ADMIN_AUTH_ENABLED
    orig_ts = auth_mod._admin_fail_ts
    auth_mod.ADMIN_TOKEN = "test-admin-token"
    auth_mod.ADMIN_AUTH_ENABLED = True
    auth_mod._admin_fail_ts = {}
    try:
        codes = [client.get("/api/admin/models",
                            headers={"X-Admin-Token": "wrong-token"}).status_code
                 for _ in range(22)]
        check("前 20 次失败返回 401", codes[:20].count(401) == 20, f"got {codes[:20]}")
        check("第 21 次起限流返回 429", codes[20] == 429, f"got {codes[20]}")
    finally:
        auth_mod.ADMIN_TOKEN = orig_token
        auth_mod.ADMIN_AUTH_ENABLED = orig_enabled
        auth_mod._admin_fail_ts = orig_ts


if __name__ == "__main__":
    _TESTS = [
        test_csp_header,
        test_file_view_escape,
        test_admin_fail_throttle,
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
