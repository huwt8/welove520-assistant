#!/usr/bin/env python3
"""按账号的单实例锁：**同一台机器上，一个账号只允许一个看板进程**。

为什么不用 Qt 的 `QLockFile`（2026-10-19 实拍）
---------------------------------------------
窗口被强杀（任务管理器 / 后台任务结束 / 关机时没走 `closeEvent`）会在盘上留下
`data/accounts/<id>/dashboard.lock`。`QLockFile` 的「陈旧锁」判定在 Windows 上不可靠：
再启动就弹「这个账号已经有一个看板在跑」，而那个进程其实早没了 ——
多账号要能**同时**跑，这条必须先硬起来。

现在的口径
----------
锁文件里写 `{"pid", "account", "started_ms", "argv"}`：

* 启动时先**判 pid 是否还活着**（Windows 用 `OpenProcess` + `GetExitCodeProcess`，
  其余用 `os.kill(pid, 0)`）；
* 进程已经没了 → 直接删掉旧锁接管（并把「接管」这件事告诉调用方，写进日志）；
* 进程还活着 → 拒绝，并把「哪个 pid、什么时候、哪个号」讲清楚；
* 文件坏了 / 是上个世纪的残留 → 当陈旧处理；
* 退出时只删**自己那把**（pid 对得上），不误删别人的。

一账号一把锁 = 一个号仍然只开一个窗口；不同账号各开各的，互不相干。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

#: 锁文件里的时间戳超过这么多天，无论 pid 是否「活着」都当残留（pid 会被系统复用）
STALE_DAYS = 7


def _pid_alive(pid: int) -> bool:
    """这个 pid 现在还有进程在跑吗（跨平台）。"""
    if pid <= 0:
        return False
    if os.name == "nt":                                   # Windows
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return int(code.value) == 259             # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 —— 查不了就当它活着（宁可多问一句，别开双份）
            return True
    try:                                                  # POSIX
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return True


class AccountLock:
    """`data/accounts/<id>/dashboard.lock` 的读写器（同一账号一把）。"""

    def __init__(self, path: Path | str, account: str = ""):
        self.path = Path(path)
        self.account = str(account or "")
        self.held = False
        self.took_over = 0          # 接管了哪个死掉的 pid（0 = 没接管）

    # ---- 读 ----
    def read(self) -> dict | None:
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if not raw:
            return None
        try:
            info = json.loads(raw)
        except ValueError:
            return None
        return info if isinstance(info, dict) else None

    def _payload(self) -> dict:
        return {"pid": os.getpid(), "account": self.account,
                "started_ms": int(time.time() * 1000),
                "argv": " ".join(sys.argv[:4])[:300]}

    def _remove(self) -> bool:
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _too_old(self, info: dict) -> bool:
        started = int(info.get("started_ms") or 0)
        if not started:
            try:
                started = int(self.path.stat().st_mtime * 1000)
            except OSError:
                return False
        return (time.time() * 1000 - started) > STALE_DAYS * 86_400_000

    # ---- 拿 / 放 ----
    def acquire(self) -> tuple[bool, str]:
        """拿锁 → `(是否拿到, 人话说明)`。拿到后 `self.took_over` 可能是被接管的 pid。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"建目录失败（{type(exc).__name__}: {exc}）"
        for _attempt in (1, 2):
            try:
                with self.path.open("x", encoding="utf-8") as handle:
                    json.dump(self._payload(), handle, ensure_ascii=False)
                self.held = True
                return True, f"已持有锁（pid {os.getpid()}）"
            except FileExistsError:
                info = self.read()
                if info is None:
                    if self._remove():
                        continue                       # 坏文件 / 空文件：当残留，重来一次
                    return False, "锁文件不可读，也删不掉（检查目录权限）"
                pid = int(info.get("pid") or 0)
                if pid == os.getpid():
                    self.held = True
                    return True, "本进程已持有（重复加锁）"
                if not _pid_alive(pid) or self._too_old(info):
                    if not self._remove():
                        return False, f"旧锁属于已退出的进程 {pid}，但删不掉（权限？）"
                    self.took_over = pid
                    continue
                return False, self.describe_conflict(info)
            except OSError as exc:                     # 只读目录等
                return False, f"锁文件写不了（{type(exc).__name__}: {exc}）"
        return False, "拿不到锁（重试后仍被占用）"

    def describe_conflict(self, info: dict | None = None) -> str:
        info = info if info is not None else (self.read() or {})
        pid = info.get("pid")
        started = int(info.get("started_ms") or 0)
        when = (time.strftime("%m-%d %H:%M", time.localtime(started / 1000))
                if started else "时间不明")
        account = info.get("account") or self.account or "?"
        return f"账号 {account} 已被进程 {pid} 占用（{when} 启动）"

    def release(self) -> bool:
        """只删**自己**那把锁（pid 对不上就不动，避免误删别的窗口）。"""
        info = self.read() or {}
        if int(info.get("pid") or 0) != os.getpid():
            return False
        ok = self._remove()
        self.held = False
        return ok


# ============================================================================
# 自检
# ============================================================================

def _selftest() -> int:
    import tempfile

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sub" / "dashboard.lock"

        lock = AccountLock(path, account="A")
        ok, why = lock.acquire()
        check("空目录会自动建出来，并拿到锁", ok and path.is_file(), why)
        info = lock.read() or {}
        check("锁里写了 pid / 账号 / 启动时刻",
              int(info.get("pid") or 0) == os.getpid() and info.get("account") == "A"
              and int(info.get("started_ms") or 0) > 0, str(info))

        check("同一进程重复加锁 → 幂等成功", AccountLock(path, "A").acquire()[0])
        check("释放后文件消失", lock.release() and not path.exists())

        # 死进程留下的锁：直接接管
        path.write_text(json.dumps({"pid": 999_999, "account": "B",
                                    "started_ms": int(time.time() * 1000)}), encoding="utf-8")
        thief = AccountLock(path, "A")
        ok, why = thief.acquire()
        check("旧进程已退出 → 接管，不弹「已经有一个在跑」",
              ok and thief.took_over == 999_999, f"{why} / 接管 {thief.took_over}")
        check("接管后锁里是本进程", int((thief.read() or {}).get("pid") or 0) == os.getpid())

        # 活进程占着：拒绝，并说清是谁
        thief.release()
        path.write_text(json.dumps({"pid": 424_242, "account": "B",
                                    "started_ms": int(time.time() * 1000)}), encoding="utf-8")
        real_alive = globals()["_pid_alive"]
        globals()["_pid_alive"] = lambda pid: True        # 假装 424242 还活着
        try:
            blocked = AccountLock(path, "A")
            ok, why = blocked.acquire()
            check("别的进程还在跑 → 拒绝", not ok and "424242" in why, why)
            check("拒绝时不删别人的锁", path.exists() and not blocked.held)
            check("别人的锁，我不会去释放", not blocked.release() and path.exists())
        finally:
            globals()["_pid_alive"] = real_alive

        # 坏文件 / 空文件：当残留
        path.write_text("这不是 json", encoding="utf-8")
        broken = AccountLock(path, "A")
        check("坏锁文件当残留 → 能接管", broken.acquire()[0], broken.path.read_text(encoding="utf-8")[:40])
        broken.release()

        # 太老的锁（pid 被系统复用的情况）
        path.write_text(json.dumps({"pid": os.getpid() + 12345, "account": "C",
                                    "started_ms": int((time.time() - 8 * 86400) * 1000)}),
                        encoding="utf-8")
        old = AccountLock(path, "C")
        ok, why = old.acquire()
        check("超过 7 天的残留锁 → 也接管", ok, why)
        old.release()

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        sys.stdout.write(("  ✓ " if ok else "  ✗ ") + name + (f"  {detail}" if detail else "") + "\n")
    sys.stdout.write(f"dashboard_lock 自检：{passed}/{len(checks)} 项通过\n")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    sys.stdout.write(f"{Path(__file__).name}：用 --selftest 跑自检\n")
