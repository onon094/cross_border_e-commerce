"""跨境电商 AI Agent 平台 Streamlit 根入口（薄入口）。

仅负责确保源码目录可导入并委托 interface/streamlit 下的界面模块运行，
不包含任何业务逻辑或页面实现；同级目录不创建 pages/ 以避免触发自动多页面导航。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ecommerce_agent_platform.interface.streamlit.app import run_app


if __name__ == "__main__":
    run_app()
