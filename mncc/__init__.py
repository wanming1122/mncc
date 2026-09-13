"""mncc —— mini Claude Code：终端里的 AI 编程助手。"""

import sys

__version__ = "0.1.0"


def force_utf8_stdio() -> None:
    """Windows 控制台默认 GBK，统一 UTF-8 避免乱码（§3）；不可重配时静默跳过。

    cli 与 bench 的三个入口共用；只应在各入口的 main() 里显式调用（import 不执行）。
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
