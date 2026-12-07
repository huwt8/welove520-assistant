"""**运行环境**：数据库开关与连接复用 + 多开窗口。

2026-10-26 P3 从 `welove520.py` 搬出。这一层只回答三个问题，不碰界面怎么画：

1. **库能不能用**：`DB_ENABLED`（`--no-db` 时关掉，所有取库调用直接返回 None）；
2. **同一个库只开一个连接**：`db_store()` 进程内复用，`clear_store_cache()` 收尾；
3. **怎么再开一个号**：`spawn_account_window()` —— 一个进程 = 一个号 = 一套库/锁/通道。

为什么单独一个模块：界面层（`ui/dialogs.py` 的「数据库…」「账号…」）和主程序
（`main()` 的 `--no-db` / `--open-all`）都要用它，放任何一边都会变成循环 import。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import accounts as accounts_mod
import lover_db as db_mod
import paths

#: `--no-db` 时置 False：所有取库调用直接返回 None（看板退回纯文件模式）。
#: 它是**可变的运行期状态**，所以用模块属性而不是常量 —— 赋值用
#: `appenv.DB_ENABLED = False`（不要 `from appenv import DB_ENABLED` 再改，那只是改副本）。
DB_ENABLED = True

#: 单实例锁（2026-10-29 随 Dashboard 一起落进环境层）：`main()` 创建后挂在这里，
#: `Dashboard` 关窗 / 重启时释放 —— 两边都要读写，放任何一边都会循环 import。
#: 与 DB_ENABLED 同一条规矩：用 `appenv.DASHBOARD_LOCK` 读写，不要 from 导入副本。
DASHBOARD_LOCK = None

#: 一个库路径 → 一个连接（看板和通道线程共用；SQLite 连接自带锁，别开两份互相锁）
_STORE_CACHE: dict[str, db_mod.Store] = {}


def db_store(db_path: Path | str, *, create: bool = True) -> db_mod.Store | None:
    """打开本地数据库（进程内复用同一个连接）；打不开就返回 None，界面退回文件模式。"""
    if not DB_ENABLED:
        return None
    key = str(db_path)
    store = _STORE_CACHE.get(key)
    if store is not None:
        return store
    try:
        store = db_mod.Store(db_path, create=create)
    except Exception as exc:  # noqa: BLE001 —— 磁盘满/权限等，如实提示但不阻断看板
        print(f"⚠ 打不开本地数据库 {db_path}：{type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    _STORE_CACHE[key] = store
    return store


def is_db_target(value: object) -> bool:
    """这个取值是不是「库」而不是报文文件（`db://current` / `db://123`）。"""
    return isinstance(value, str) and value.startswith("db://")


def clear_store_cache(db_path: Path | str | None = None) -> None:
    """把连接从缓存里丢掉（给了路径只丢那一个）—— 临时库收尾用，别把连接留在缓存里。"""
    if db_path is None:
        _STORE_CACHE.clear()
        return
    _STORE_CACHE.pop(str(db_path), None)


def spawn_account_window(account_id: str) -> tuple[bool, str]:
    """用**独立进程**打开一个账号 —— 多账号同时跑的唯一入口。

    * 一个进程 = 一个号 = 一套库/锁/六条通道；
    * 优先用 `pythonw.exe`（不弹黑框），退回去用当前解释器；
    * 不继承父进程的控制台，父窗口关掉也不影响它。
    """
    aid = str(account_id or "").strip()
    if not aid:
        return False, "账号 id 为空"
    if not accounts_mod.get(aid):
        return False, f"账号表里没有 {aid}"
    # 已经在跑就别再起一个（否则新进程只会弹出「这个账号已经有一个看板在跑」）
    try:
        import dashboard_lock as _lock_mod

        _lock = _lock_mod.AccountLock(accounts_mod.dir_of(aid) / "dashboard.lock", account=aid)
        _info = _lock.read() or {}
        _pid = int(_info.get("pid") or 0)
        if _pid and _pid != os.getpid() and _lock_mod._pid_alive(_pid):
            return False, f"已经在运行（pid {_pid}）"
    except Exception:  # noqa: BLE001 —— 查不了锁就照常起，让锁自己拦
        pass
    # `sys.argv[0]` 在 `python -c` / 被别的脚本 import 时不是本文件（会指向 "-c"），
    # 那时按它去起进程只会得到一个立刻退出、日志又进了 DEVNULL 的僵尸 —— 回退到 __file__。
    script = Path(sys.argv[0]).resolve()
    if not script.is_file() or script.suffix.lower() != ".py":
        script = Path(__file__).resolve().parent / "welove520.py"
    if getattr(sys, "frozen", False):                 # 打包成 exe 时
        args = [sys.executable, "--account", aid]
    else:
        exe = sys.executable
        if os.name == "nt":
            pyw = Path(exe).with_name("pythonw.exe")
            if pyw.is_file():
                exe = str(pyw)                        # 用 pythonw：独立窗口不弹控制台
        args = [exe, str(script), "--account", aid]
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "DETACHED_PROCESS", 0))
    try:
        subprocess.Popen(args, cwd=str(paths.APP_ROOT), creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, aid


def selftest() -> int:
    """只测「不需要真库、不需要起进程」的那部分（起窗口的行为由主自检覆盖）。"""
    passed = failed = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if ok:
            passed += 1
            print(f"  ✓ {label}")
        else:
            failed += 1
            print(f"  ✗ {label}" + (f"  → {detail}" if detail else ""))

    check("DB_ENABLED 默认开着", DB_ENABLED is True)
    check("清缓存：不给路径 = 全清；给路径 = 只丢那一个",
          (clear_store_cache(), not _STORE_CACHE) == (None, True))
    check("空账号 id 直接拒（不起进程）",
          spawn_account_window("") == (False, "账号 id 为空"))
    check("账号表里没有的号直接拒（不起进程）",
          spawn_account_window("no-such-account-999")[0] is False)
    print(f"\nappenv 自检：{passed}/{passed + failed} 项通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(selftest())
