#!/usr/bin/env python3
"""看板卡顿探针（离屏、只读）：量每个页面的渲染耗时 / 控件数 / 反复热更新会不会涨。

只读保证：所有自动化全关（不发包）、persist_prefs=False（不写偏好）。
用法：
    python perf_probe.py              # 全部量一遍
    python perf_probe.py --ticks 60   # 倒计时模拟拍数
"""
from __future__ import annotations

import argparse
import gc
import os
import statistics
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # 必须最先设置

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import catalog as catalog_mod          # noqa: E402
import welove520 as W                  # noqa: E402

from PySide6.QtCore import QEvent      # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402


def drain(app) -> None:
    """把 deleteLater 的待析构对象清掉，控件数才不会虚高（skill 的教训）。"""
    for _ in range(6):
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def widgets_of(window) -> int:
    return len(window.findChildren(QWidget))


def rss_mb() -> float:
    try:
        import psutil
        proc = psutil.Process()
        return proc.memory_info().rss / 1e6
    except Exception:
        return -1.0


def timeit(fn, n: int = 3, label: str = "") -> dict:
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    return {"label": label, "avg": statistics.mean(ts), "max": max(ts)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ticks", type=int, default=120,
                        help="倒计时模拟拍数（默认 120 = 模拟 2 分钟的每秒重画）")
    parser.add_argument("--db", default=None, help="指定账号库（默认用数据源列表第一个）")
    args = parser.parse_args()

    app = QApplication([])
    cat = catalog_mod.get_catalog()

    # ---- 选数据源：真账号库（只读目的，但复用看板同一条读路径）----
    target = args.db or W.DB_TARGET
    if args.db:
        target = f"db://{args.db}"
    print(f"数据源：{target}")

    doc, meta = W.load_target(target, W.DB_PATH if hasattr(W, "DB_PATH") else None)
    pages = W.build_pages(doc, cat, meta)
    print(f"规划 {len(pages)} 页")

    window = W.Dashboard(target, pages, meta, db_path=W.DB_PATH,
                         auto_sync=False, auto_refresh=False, tick_sync=False,
                         auto_harvest=False, auto_factory=False, auto_checkin=False,
                         auto_nest=False, auto_market=False, auto_npc=False,
                         auto_train=False, auto_panda=False,
                         auto_giftbox=False, auto_ad=False,
                         countdown_refresh=True, persist_prefs=False)
    window.resize(1280, 900)
    window._last_doc = doc
    window.fill(pages, meta)
    window.show()
    app.processEvents()
    drain(app)

    base_widgets = widgets_of(window)
    print(f"\n[基线] 控件 {base_widgets} ｜ RSS {rss_mb():.0f} MB")

    # ---- 1) 每页首渲染耗时 + 各页控件数 ----
    print("\n[每页渲染]（首次 apply 到该页 + processEvents）")
    page_times = []
    for page in pages:
        pid = page["id"]
        view = window._views.get(pid)
        if view is None:
            continue
        sig = view._sig
        view._sig = None                    # 强制重画一次
        row = window._page_rows.get(pid)
        if row is not None:
            window.nav.setCurrentRow(row)
        app.processEvents()
        t0 = time.perf_counter()
        view.apply(page)
        app.processEvents()
        page_times.append((time.perf_counter() - t0) * 1000)
        view._sig = sig
        drain(app)
        print(f"  {pid:<12} {page_times[-1]:8.1f} ms ｜ 控件 {widgets_of(window)}")
    slow = sorted(zip([p['id'] for p in pages], page_times), key=lambda x: -x[1])[:5]
    print("  最慢 5 页：", ", ".join(f"{pid} {ms:.0f}ms" for pid, ms in slow))

    # ---- 2) 倒计时每秒重画：连拍 N 次，看耗时与控件数是否稳定 ----
    window.nav.setCurrentRow(window._page_rows.get("fields"))
    app.processEvents()
    print(f"\n[倒计时 {args.ticks} 拍]（每拍一次 refresh_countdown_page，模拟每秒）")
    costs = []
    results = {}
    t0_all = time.perf_counter()
    for _ in range(args.ticks):
        t0 = time.perf_counter()
        res = window.refresh_countdown_page()
        app.processEvents()
        costs.append((time.perf_counter() - t0) * 1000)
        results[res] = results.get(res, 0) + 1
    drain(app)
    print(f"  结果分布 {results} ｜ avg {statistics.mean(costs):.1f} ms / "
          f"p95 {sorted(costs)[int(len(costs)*0.95)]:.1f} ms / max {max(costs):.1f} ms"
          f" ｜ 整段 {time.perf_counter()-t0_all:.1f}s")
    print(f"  拍完控件 {widgets_of(window)}（基线 {base_widgets}） ｜ RSS {rss_mb():.0f} MB")

    # ---- 3) 全量刷新（load_source）× 5：控件数会不会一路涨 ----
    print("\n[全量刷新 × 5]（load_source，同一份数据应被指纹跳过）")
    for i in range(5):
        t0 = time.perf_counter()
        stats = window.load_source(target, reason="probe", auto=False)
        app.processEvents()
        drain(app)
        print(f"  第{i+1}次 {stats} ｜ {(time.perf_counter()-t0)*1000:.0f} ms ｜ "
              f"控件 {widgets_of(window)} ｜ RSS {rss_mb():.0f} MB")

    # ---- 4) 状态栏/心跳类： TickScheduler.poll 一拍的成本 ----
    try:
        t0 = time.perf_counter()
        for _ in range(5):
            window._scheduler.poll()
        app.processEvents()
        print(f"\n[TickScheduler.poll × 5] {(time.perf_counter()-t0)*1000:.1f} ms")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[TickScheduler.poll] 跳过：{exc}")

    window.close()
    drain(app)
    print(f"\n[收尾] 控件 {widgets_of(window)} ｜ RSS {rss_mb():.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
