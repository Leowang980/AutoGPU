"""AutoGPU 命令行入口。"""

from __future__ import annotations

import argparse
import sys

from autogpu.app import AutoGPUApp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autodl",
        description="AutoDL 实例克隆与自动抢卡 TUI 工具（支持同时拷贝系统盘和数据盘）",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="启动离线演示模式（使用本地模拟数据体验完整 TUI 流程，不触碰真实账号）",
    )
    args = parser.parse_args(argv)

    app = AutoGPUApp(demo=args.demo)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
