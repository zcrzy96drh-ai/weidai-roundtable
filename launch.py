#!/usr/bin/env python3
"""
一键启动 — weidai-roundtable
双击 启动.command 或在终端运行: python3 launch.py
"""
import argparse
import sys, subprocess
from pathlib import Path

from config.constants import VERSION

PROJECT_DIR = Path(__file__).parent
VENV_PYTHON = PROJECT_DIR / "venv" / "bin" / "python3"
SERVER = PROJECT_DIR / "server.py"

BANNER = """
\033[36m╔══════════════════════════════════════════════════╗
║     🤖  weidai-roundtable  v{VERSION:<20}║
║                                                  ║
║  🏠  群聊: http://127.0.0.1:{port}                  ║
║  📊  监控: http://127.0.0.1:{port}/dashboard         ║
║  📖  API:  http://127.0.0.1:{port}/docs              ║
║                                                  ║
║  按 Ctrl+C 停止服务                               ║
╚══════════════════════════════════════════════════╝\033[0m
"""

def main():
    if not VENV_PYTHON.exists():
        print("❌ 虚拟环境未找到")
        print("请先运行: python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="weidai-roundtable 一键启动")
    parser.add_argument("--port", type=int, default=8899, help="服务端口（默认 8899）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()
    port = args.port
    no_browser = args.no_browser

    _banner = BANNER.format(port=port, VERSION=VERSION)
    print(_banner)

    try:
        # 浏览器打开由 server.py 统一负责（launch 不再自开，避免双标签页）
        args = [str(VENV_PYTHON), str(SERVER), "--port", str(port)]
        if no_browser:
            args.append("--no-browser")
        result = subprocess.run(args)
        if result.returncode != 0:
            print(f"\n\033[31m❌ 服务异常退出，返回码 {result.returncode}\033[0m")
            sys.exit(result.returncode)
    except KeyboardInterrupt:
        print("\n\033[32m✅ 服务已停止\033[0m")

if __name__ == "__main__":
    main()
