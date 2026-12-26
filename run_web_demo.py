#!/usr/bin/env python3
"""一键启动路线 A 本地 Web 演示：python run_web_demo.py [--port 8508] [--host 127.0.0.1]

仅依赖 Python 标准库（>=3.10）与仓库自身代码，断网可运行。
默认监听 127.0.0.1:8508；可选 --host 0.0.0.0 用于服务器部署。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
SRC = HERE / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ecommerce_agent_platform.interface.web.server import main  # noqa: E402

if __name__ == "__main__":
    main()
