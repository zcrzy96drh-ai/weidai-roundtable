#!/usr/bin/env python3
"""
§七：统一测试 runner —— 此前 5 个测试文件只能手动逐个跑（无统一入口）。

用法：./venv/bin/python3 tests/run_all.py
每个文件独立子进程执行（隔离库相互独立），任一失败返回非零。
"""
import subprocess
import sys
from pathlib import Path

# 自动发现 tests 目录下的测试文件（以 test_ 开头，以 .py 结尾）
def _discover_tests():
    """自动发现测试文件，按字母排序保证执行顺序稳定"""
    test_dir = Path(__file__).parent
    files = sorted([f.name for f in test_dir.glob("test_*.py")])
    return files


FILES = _discover_tests()

ROOT = Path(__file__).parent.parent
PY = ROOT / "venv" / "bin" / "python3"
if not PY.exists():
    # CI/无 venv 环境：回退当前解释器（依赖已由 pip install -r requirements.txt 就位）
    PY = Path(sys.executable)

failed = []
incomplete = []
total = 0
for f in FILES:
    # 2026-10-06 审查修复：加超时——单个测试文件挂死会拖死整个 runner（无限等待）
    try:
        r = subprocess.run([str(PY), str(Path(__file__).parent / f)],
                           capture_output=True, text=True, timeout=1200)
    except subprocess.TimeoutExpired as e:
        # 2026-10-13（P1-71）：超时分支此前直接 continue，已产出的通过数整段丢弃，
        # 汇总里看不出「跑了一半」。现在单独记 INCOMPLETE 并尽量回显已产出内容。
        failed.append(f)
        incomplete.append(f)
        _partial = e.stdout or ""
        if isinstance(_partial, bytes):
            _partial = _partial.decode("utf-8", "replace")
        _tail = [ln for ln in _partial.splitlines() if "通过" in ln and "失败" in ln]
        print(f"{f:32} 超时（>1200s，已终止） 已产出汇总: {_tail[-1] if _tail else '<无>'}")
        continue
    tail = [ln for ln in (r.stdout + r.stderr).splitlines()
            if ("通过" in ln and "失败" in ln) or ("passed" in ln and "failed" in ln)]
    # 2026-11-29：正则此前只认中文汇总行，而 test_monitor_db.py 输出英文
    # 「结果: 12 passed, 0 failed」——匹配失败被判「未找到汇总行」，永久红。
    # 现同时接受两种口径（措辞漂移仍按下方 m is None 显式判失败）。
    passed = tail[-1] if tail else ""
    # 提取数字（跳过项可选，见 test_engine_mock 的 SKIPPED 汇总）
    import re
    m = re.search(r"通过 (\d+) 项，失败 (\d+) 项(?:，跳过 (\d+) 项)?", passed)
    if m is None:
        # 2026-11-29：第二口径——test_monitor_db.py 输出英文「结果: 12 passed, 0 failed」。
        # 第三组固定可缺省：英文口径无跳过项，下方 int(m.group(3) or 0) 依赖三组齐全。
        m = re.search(r"(\d+) passed, (\d+) failed(?:, (\d+) skipped)?", passed)
    if m is None:
        # 2026-10-06 复核：汇总行缺失（措辞漂移/子进程早期崩溃）此前静默计 0
        # 且可能整轮标「通过」——显式判失败（总数与真实脱节不可静默）
        failed.append(f)
        print(f"{f:32} ⚠️ 未找到汇总行（措辞漂移或子进程崩溃）: {passed or r.returncode}")
        print((r.stdout + r.stderr)[-800:])
        continue
    n = int(m.group(1))
    _n_failed = int(m.group(2))
    _skipped = int(m.group(3) or 0)
    total += n
    print(f"{f:32} {passed}")
    if _skipped:
        print(f"{'':32} （含跳过 {_skipped} 项，需在目标环境复跑确认）")
    # 2026-11-29：汇总行自报失败数也必须计入——此前只看 returncode，
    # 若某测试忘了 sys.exit(非零)，「N failed」会被当成全绿。
    if r.returncode != 0 or _n_failed > 0:
        failed.append(f)
        # 2026-12-18：失败时必须透传**失败项名字**。此前只打尾部 800 字符，
        # 而尾部往往是 httpx/日志噪音——CI 红了却看不到是哪条断言失败
        # （首轮 CI 实测：171/172 通过，1 项失败，日志里找不到是谁）。
        detail = [ln for ln in (r.stdout + r.stderr).splitlines()
                  if "失败项" in ln or "❌" in ln]
        for ln in detail[-10:]:
            print(f"  ↳ {ln.strip()[:200]}")
        print((r.stdout + r.stderr)[-800:])

print("=" * 62)
print(f"合计通过 {total} 项，失败文件 {len(failed)} 个"
      + (f"，其中超时未完成 {len(incomplete)} 个" if incomplete else ""))
if failed:
    print("失败:", failed)
    sys.exit(1)
print("全部通过 🎉")
