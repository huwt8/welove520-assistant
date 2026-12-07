"""两个「不看数据、只管节奏」的 Qt 对象。

* `DataWatcher` —— 盯数据源（库文件或报文）变了没有：变了发一次 `changed`（带抖动合并）；
* `TickScheduler` —— 本地计时心跳：每 5 秒重算「还有多久到期」，到点重画（**零发包**）。

2026-10-26 P3 从 `welove520.py` 搬出。两者都不认识任何玩法：判据在外面算，
这里只回答「什么时候再算一次」，所以业务怎么改、加多少通道，这个文件都不用动。

`welove520.py` 仍然把这两个类和四个节奏常量导回去，`Dashboard` 与自检无需改动。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

import appenv
import lover_db as db_mod
import lover_pace as pace_mod
import lover_tick as tick_mod
from appenv import is_db_target

#: 盯数据源指纹的间隔（一次 stat 的成本 < 0.1ms）
WATCH_INTERVAL_MS = 1000
#: 抖动合并：别的脚本可能连写好几个文件，等它写完再刷
WATCH_DEBOUNCE_MS = 400
#: 本地计时心跳：5 秒一次（只读库算倒计时，零发包）
TICK_INTERVAL_MS = 5000
#: 历史上「兜底对齐」用；定时采集已停用，仅保留常量
IDLE_REALIGN_MS = 600_000

#: 默认库路径（`--db` 会显式传进来，这里只是签名默认值）
DB_PATH = db_mod.DEFAULT_DB

WATCH_INTERVAL_MS = 1000    # 盯数据源指纹的间隔（一次 stat 的成本 < 0.1ms）


WATCH_DEBOUNCE_MS = 400     # 抖动合并：别的脚本可能连写好几个文件，等它写完再刷


TICK_INTERVAL_MS = 5000     # 本地计时心跳：5 秒一次（只读库算倒计时，零发包）


IDLE_REALIGN_MS = 600_000      # 历史上「兜底对齐」用；定时采集已停用，仅保留常量


class TickScheduler(QObject):
    """**本地计时驱动器**：秒级重算「还有多久到期」，到点就把界面刷成最新推算。

    ★ 它**不发包**（2026-10-19 用户要求定稿）：采集只由**事件**触发 ——
      某次操作失败了，或者服务器与本机状态对不上（`refresh_now()`）。
      按时间自动取数已经被拿掉，理由：
        * 配额有限（现在是每小时 60 次；此前是 24 小时 60 次），定时取数会把它摊薄，
          真正需要对齐时反而取不到（2026-10-19 实测：启动对齐被「额度预算」拦死）；
        * 「到点」只是本地时钟的推算，真正该不该发请求取决于**服务端有没有变化**，
          而服务端有变化时，我们的下一次操作会立刻撞上 20002/20006 —— 那才是最该
          取数的时刻，比任何定时都准。

    所以这里只剩一件事：**到点重画**（零发包）。只 `load_source()` 重读本地库，
    时间戳一变，`hv.maturity()` 之类的推算就从「生长中」变成「可收」。
    """

    ticked = Signal(dict)            # 每次心跳的汇总（给状态栏）
    due_changed = Signal(int)        # 到点集合发生变化（参数：现在到点的件数）
    # 保留信号只为兼容旧调用方；**本类永远不会 emit**（采集改由事件驱动）
    fetch_requested = Signal(str)

    def __init__(self, parent, *, store_getter, enabled: bool = True,
                 interval_ms: int = TICK_INTERVAL_MS, policy=None, parent_widget=None):
        super().__init__(parent)
        self._store_getter = store_getter
        self._enabled = bool(enabled)
        self._policy = policy
        self._last_ready: tuple = ()
        self._error = ""
        self._timer = QTimer(self)
        self._timer.setInterval(max(1000, int(interval_ms)))
        self._timer.timeout.connect(self.poll)

    # ---- 开关 ----
    def start(self) -> None:
        self._timer.start()
        self.poll()

    def stop(self) -> None:
        self._timer.stop()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if self._enabled:
            self.poll()
        else:
            self.lbl_reset()

    def set_interval(self, interval_ms: int) -> None:
        self._timer.setInterval(max(1000, int(interval_ms)))

    def interval_ms(self) -> int:
        return int(self._timer.interval())

    def _idle_realign_ms(self) -> int:
        """（保留给外部查询）曾经用于「兜底对齐」，现在本类不再按它发包。"""
        try:
            return int(self._policy.interval_for(pace_mod.REASON_TIMER))
        except Exception:  # noqa: BLE001
            return IDLE_REALIGN_MS

    def lbl_reset(self) -> None:
        self.ticked.emit({})

    # ---- 心跳 ----
    def poll(self) -> None:
        """一次心跳：算到期 → 通知界面 → 必要时（且节流允许）请求采集。"""
        try:
            store = self._store_getter()
        except Exception as error:  # noqa: BLE001 —— 库不可用不该让定时器炸
            self._error = f"{type(error).__name__}: {error}"
            return
        if store is None:
            self._error = "没有可用数据库"
            return
        try:
            dues, snap = tick_mod.scan(store)
            info = tick_mod.summarize(dues, snap)
            ready = [item for item in dues if item.due_ms <= info["now_ms"]]
            pace_info = None
            try:
                pace_info = pace_mod.status(store, policy=self._policy,
                                            now_ms=info["now_ms"])
            except Exception:  # noqa: BLE001 —— 节流信息只用于展示，失败不影响计时
                pace_info = None
            info["pace"] = pace_info
            info["ready_list"] = [
                {"kind": item.kind, "id": item.id, "label": item.label,
                 "left_ms": item.due_ms - info["now_ms"]} for item in ready[:20]]
            signature = tuple(sorted((item.kind, item.id) for item in ready))
            changed = signature != self._last_ready
            self._last_ready = signature
            self._error = ""
            self.ticked.emit(info)
            if changed:
                self.due_changed.emit(len(ready))
            if not self._enabled:
                return
            # ⚠ **这里不再发包**（2026-10-19 定稿）。
            #   原来有两支：有到点事项 → REASON_AUTO；一个都没有 → REASON_TIMER 低频兜底。
            #   两支都要过「最小间隔 + 额度预算」，结果是「按时间把配额花掉」，
            #   真正需要对齐（操作失败/失步）时反而没额度。
            #   采集现在只走 `MainWindow.refresh_now()`：由「操作失败 / 服务端与本机
            #   不一致」触发，不看时间、不受节流时间闸门约束。
        except Exception as error:  # noqa: BLE001 —— 定时器永远不许把窗口带崩
            self._error = f"{type(error).__name__}: {error}"


class DataWatcher(QObject):
    """盯「数据源变了没有」：变了就发一次 `changed`（带抖动合并），看板据此热更新。

    用**文件指纹轮询**（mtime_ns + size）而不是 QFileSystemWatcher：
    SQLite 在 WAL 模式下写数据时会创建/删除 `-wal`/`-shm`，Windows 上
    QFileSystemWatcher 对这类「原子替换」时灵时不灵；而一次 `stat()` 的成本
    在 0.1ms 以下，1 秒轮一回完全可以忽略。

    数据源可以是数据库（看 `lover.sqlite3` + `-wal` + `-shm` 三个文件）或报文文件。
    **别的进程写库也算变化**（比如 `harvest_lover_crops.py` 收获后回写），
    所以「收获完，看板自己就换成空地」这件事不需要任何手工刷新。
    """

    changed = Signal(str)

    def __init__(self, parent, target, db_path: Path | str = DB_PATH,
                 interval_ms: int = WATCH_INTERVAL_MS):
        super().__init__(parent)
        self._target = target              # callable → 当前数据源的取值
        self.db_path = Path(db_path)
        self._sig: object = None
        self._pending: str | None = None
        self._paused = False
        self._timer = QTimer(self)
        self._timer.setInterval(max(200, int(interval_ms)))
        self._timer.timeout.connect(self.poll)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(WATCH_DEBOUNCE_MS)
        self._debounce.timeout.connect(self.flush)

    # ---- 指纹 ----
    @staticmethod
    def _stamp(path: Path) -> tuple:
        try:
            info = path.stat()
        except OSError:
            return (str(path), None, None)
        return (str(path), info.st_mtime_ns, info.st_size)

    def signature(self) -> tuple:
        target = str(self._target() or "")
        if is_db_target(target):
            return ("db", tuple([self._stamp(self.db_path)]
                                + [self._stamp(Path(str(self.db_path) + suffix))
                                   for suffix in ("-wal", "-shm")]))
        return ("file", self._stamp(Path(target)))

    # ---- 时钟 ----
    def start(self) -> None:
        self._sig = self.signature()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._debounce.stop()

    def set_interval(self, interval_ms: int) -> None:
        self._timer.setInterval(max(200, int(interval_ms)))

    def interval_ms(self) -> int:
        return int(self._timer.interval())

    def pause(self, paused: bool = True) -> None:
        """发包/写库期间先别刷（自己写的变动不该触发一轮重画）。"""
        self._paused = bool(paused)

    def mark_seen(self) -> None:
        """把当前指纹记为基线：刚自己重读过数据，不必再刷一遍。"""
        self._sig = self.signature()
        self._pending = None

    def describe(self) -> str:
        target = str(self._target() or "")
        return "本地数据库" if is_db_target(target) else f"报文 {Path(target).name}"

    # ---- 轮询 ----
    def poll(self) -> None:
        try:
            signature = self.signature()
        except Exception:  # noqa: BLE001 —— 数据源消失/权限，静默等下一次
            return
        if signature == self._sig:
            return
        self._sig = signature
        if self._paused:
            return
        self._pending = f"{self.describe()} 有更新"
        self._debounce.start()             # 抖动合并：连写多个文件时只刷一次

    def flush(self) -> None:
        reason, self._pending = self._pending, None
        if reason:
            self.changed.emit(reason)
