#!/usr/bin/env pythonw
"""welove520 启动器 —— 用 `pythonw`（无控制台）启动时也能看见错误。

为什么需要它
------------
`pythonw.exe` 没有控制台，`welove520.py` 只要在导入期抛任何异常（缺 PySide6、
配置表损坏、库被占用…），窗口都不会出现、也看不到原因，用户只看到「黑框一闪」。
这一层做两件事：

1. **兜住所有异常**（含导入期的 `SystemExit`），把完整 traceback 追加到
   `data/startup-error.log`；
2. 用 Win32 `MessageBoxW` 弹一个原生对话框（不依赖 Qt，Qt 本身坏了也能弹），
   把最后一行错误和日志路径显示出来。

正常启动时它只做一次 `import`，然后进 `welove520.main()`，没有额外开销。
"""

from __future__ import annotations

import datetime
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOG_PATH = ROOT / "data" / "startup-error.log"


def _write_log(title: str, detail: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} {title} =====\n")
            fh.write(detail.rstrip() + "\n")
    except OSError:
        pass


def _alert(title: str, text: str) -> None:
    """原生消息框（不依赖 Qt）；失败就算了，日志已经写了。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)  # MB_ICONERROR
    except Exception:  # noqa: BLE001 —— 弹窗失败不影响写日志
        pass


def _fatal(title: str, detail: str) -> int:
    _write_log(title, detail)
    tail = [line for line in detail.strip().splitlines() if line.strip()]
    summary = tail[-1] if tail else title
    _alert("welove520 启动失败",
           f"{summary}\n\n完整信息已写入：\n{LOG_PATH}\n\n"
           f"排查：用 welove520-debug.bat 启动可以看到完整输出。")
    return 1


def main() -> int:
    # 让 welove520 看到的 argv[0] 仍是它自己，参数原样透传
    sys.argv = [str(ROOT / "welove520.py")] + sys.argv[1:]

    try:
        import welove520
    except SystemExit as exc:  # 导入期主动退出（如缺 PySide6）
        code = exc.code
        if isinstance(code, int) and code == 0:
            return 0
        detail = "\n".join(str(part) for part in exc.args) or repr(exc)
        return _fatal("导入期退出", detail + "\n" + traceback.format_exc())
    except BaseException:  # noqa: BLE001 —— 启动期任何异常都要让人看见
        return _fatal("导入失败", traceback.format_exc())

    try:
        return int(welove520.main() or 0)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int) and code == 0:
            return 0
        detail = "\n".join(str(part) for part in exc.args) or repr(exc)
        return _fatal("运行期退出", detail + "\n" + traceback.format_exc())
    except BaseException:  # noqa: BLE001
        return _fatal("运行崩溃", traceback.format_exc())


if __name__ == "__main__":
    raise SystemExit(main())
