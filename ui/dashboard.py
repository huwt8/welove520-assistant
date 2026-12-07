"""主窗口与调度层：`Dashboard` + 三条 Worker 线程 + 数据源 / 页面计划的全部胶水。

2026-10-29 P3 从 `welove520.py` 搬出（原 §一 常量、§二 载入、§三 规划层、§五 截图，
以及 FetchWorker/ActionWorker/LaneWorker 与 `Dashboard` 本体）。界面四层的最后一层：

    算数据（ui/blocks · ui/panels · ui/pages_*）
  → 画控件（ui/render · ui/dialogs）
  → 定节奏（ui/runtime）
  → 拼调度（**本文件**）

`welove520.py` 只留 `main()` 与 CLI。结构约束（自检钉死）：
* 本文件不许定义 `page_*`（新页面必须落在 `ui/pages_*.py`）；
* 本文件不许定义渲染 / 弹窗 / 节奏层的类（那些各归各的模块）；
* `appenv.py / ui/render.py / ui/runtime.py / ui/dialogs.py` 不许反向 import 本文件
  与 `welove520`（无循环依赖）。

单实例锁说明：锁对象放在 `appenv.DASHBOARD_LOCK`（环境层）—— `main()` 创建、
`Dashboard` 关窗 / 重启时释放，两边都要读写，放任何一边都会循环 import。
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# 与 welove520.py 同一条规矩：`--account <id>` 必须在 import paths 之前进环境变量。
for _index, _arg in enumerate(sys.argv):
    if _arg == "--account" and _index + 1 < len(sys.argv):
        os.environ["WELOVE520_ACCOUNT"] = sys.argv[_index + 1]

import paths  # noqa: E402

PROJECT_ROOT = paths.APP_ROOT

import catalog as catalog_mod  # noqa: E402  （共享解析层：道具/建筑名 + 字段语义）
import accounts as accounts_mod  # noqa: E402  （账号：一个号一套库，切换靠重启生效）
import appenv  # noqa: E402  （运行环境：DB 开关 / 连接复用 / 多开窗口，2026-10-26 搬出）
from appenv import db_store, is_db_target, spawn_account_window  # noqa: E402
import account_probe as probe_mod  # noqa: E402  （token → 昵称/等级/金币/容量；探测才联网）
import credentials as credentials_mod  # noqa: E402  （凭证只在弹窗里录入，源码零明文）
import lover_actions as actions_mod  # noqa: E402  （操作层：收获/种植/订单的预演与执行，界面按钮都走它）
import order_lover as order_mod  # noqa: E402  （订单：板子状态 / 判定 / 整轮跑完）
import lover_auto as auto_mod  # noqa: E402  （农田自动收获：排程 / 闸门 / 一轮执行）
import lover_db as db_mod  # noqa: E402  （本地 SQLite：启动先读它，发包后写回它）
import lover_fetch as fetch_mod  # noqa: E402  （唯一发包入口：POST /v1/game/farm/panorama）
import lover_pace as pace_mod  # noqa: E402  （采集节流：发不发 panorama 由它裁决）
import lover_tick as tick_mod  # noqa: E402  （本地计时：成熟/完工/产出的到期时刻，不发包）
import response_tables as tables_mod  # noqa: E402  （复用它的列名→中文表头映射）
import factory_lover as factory_mod  # noqa: E402  （工厂「待收」判定只认它一份口径）
import feed_lover_animals as animals_mod  # noqa: E402  （养殖：栏/动物取数与状态判定只认它一份）
import lover_lanes as lanes_mod  # noqa: E402  （任务通道：一件事一条线程，互不堵车）
import lover_freshness as frh  # noqa: E402  （数据新鲜度闸：各域的阈值只在那里定义一份）
import store_policy as sp  # noqa: E402  （库存策略：补货软顶等常量只在它那里定义一份）
import item_graph as graph_mod  # noqa: E402  （物品谱系：来源链 × 用途，缺货分析只认它一份）
import ui_prefs  # noqa: E402  （界面开关的持久化：改了立刻记住，下次启动保持）
import checkin_lover as checkin_mod  # noqa: E402  （小程序链路：每日想你 / 纪念日 / 爱情树）
import farm_signin as fsig  # noqa: E402  （农场签到：sig 链路，状态落在同一份 checkin_state.json）
import farm_giftbox as fgb  # noqa: E402  （农场宝箱：判据 + 只开免费箱）
import farm_ad_reward as far  # noqa: E402  （农场广告奖励：读 ad_leftcounts + 逐条领）
import farm_nest as fnest  # noqa: E402  （农场鸟巢：nestlist 查 + collect 收）
import farm_market as fmkt  # noqa: E402  （农场市场：刷新点查货架 + 按名单买）
import farm_npc_order as fnpc  # noqa: E402  （农场小动物：订单池 msg_type=16 + 完成/取消）
import farm_train as ftr  # noqa: E402  （农场火车：msg_type=127 车厢状态 + 领奖/装箱/缺货排产）
import farm_panda as fpd  # noqa: E402  （熊猫侦探社：msg_type=29 状态 + find/buy 买数量最多那档）
import farm_secretshop as fss  # noqa: E402  （神秘商店：coupon_shop / crystal_shop + 按名单兑换）
import farm_terrain as fter  # noqa: E402  （果树 / 花丛：状态口径 + 收获/复活/砍伐的接口说明）
import farm_fishery as ffi  # noqa: E402  （鱼饵垂钓：msg_type=104 周期 + 诱饵/海鲜这 6 件）
import data_retention as retention_mod  # noqa: E402  （数据目录滚动回收：报文按天留、流水按大小切）

# 2026-10-26 P3：页面**基元**搬到了 `ui/blocks.py`（纯 dict，不碰 Qt），这里导回来，
# 老代码与自检里的 `card/table/records/...` 调用一个字都不用改。
from ui.blocks import (  # noqa: E402
    MAX_CARD_LINES, MAX_TABLE_ROWS, TABLE_AUTO_FOLD_ROWS, TONE,
    actions, block_payload, block_signature, card, cards, fld, fmt_dur, fmt_left, fmt_ts,
    item_name, kv, kv_pairs, messages_of, note, num, page, page_signature, page_skeleton,
    glossary, records, s, table, titled, todo_block,
)

# P3：业务小面板（市场 / 熊猫 / 小动物 / 饲料厂 / 地形…）
from ui.panels import (  # noqa: E402
    _animal_source, _checkin_state, _checkin_weeks, _ctx_store, _feed_factory_blocks,
    _market_blocks, _npc_blocks, _panda_blocks, _same_snapshot,
    account_of, ad_video_now, crop_state, field_stats, fmt_ago,
    named_items, names, now_ms, report_time_ms, terrain_summary,
)

# 2026-10-26 P3：23 个页面构建函数按导航分组搬到 `ui/pages_*.py`（纯 dict，零 Qt）。
# 这里把名字导回来：`PAGE_BUILDERS`、`--dump`、自检、单页热更新全都不用改。
from ui.pages_daily import page_automation, page_checkin  # noqa: E402
from ui.pages_farm import (  # noqa: E402
    page_barn, page_factories, page_fields, page_fishery, page_goods, page_orchard,
    page_yards,
)
from ui.pages_biz import (  # noqa: E402
    page_kitchen, page_market, page_nest, page_npc, page_orders, page_panda,
    page_secret_shop, page_train,
)
# 2026-10-31：「其他 / 其余 / 总览」三个板块整组下线，`pages_ref` 只剩原始报文一页。
from ui.pages_ref import page_raw  # noqa: E402

# 2026-10-26 P3：渲染层（Qt：卡片/表格/操作区/可折叠块/PageView）搬到 `ui/render.py`。
# 它只认 dict 的形状、不认识业务，所以这里导回名字即可，`Dashboard` 与自检都不用改。
from ui.render import (  # noqa: E402
    ActionHub, AutoHeightScrollArea, ElidedLabel, FlowHost, FlowLayout, PageView,
    _collapsible_hint, _flow_label, _label, _make_actions, _make_card, _make_cards,
    _make_kv, _make_note, _make_raw, _make_switches, _make_table, _relayout_after_toggle,
    _wrap_collapsible, build_block, enable_height_for_width,
    AUTOSAVE_DEBOUNCE_MS,  # 自检里比 timer.interval() 用的
)

# 2026-10-26 P3：四个弹窗（登录选号 / 账号 / 数据库 / 凭证）搬到 `ui/dialogs.py`。
# 2026-10-26 P3：节奏层（盯数据源 / 本地计时心跳）搬到 `ui/runtime.py`。
from ui.runtime import (  # noqa: E402
    IDLE_REALIGN_MS, TICK_INTERVAL_MS, WATCH_DEBOUNCE_MS, WATCH_INTERVAL_MS,
    DataWatcher, TickScheduler,
)

from ui.dialogs import (  # noqa: E402
    AccountDialog, CredentialDialog, DatabaseDialog, LoginDialog,
)


# ============================================================================
# 四、渲染层（PySide6）
# ============================================================================

try:  # pragma: no cover - 环境缺少 PySide6 时给出明确提示
    from PySide6.QtCore import QObject, QPoint, QRect, QSize, Qt, QThread, QTimer, Signal
    from PySide6.QtGui import QFont, QTextOption
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog, QMenu,
        QDialogButtonBox,
        QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel,
        QLayout, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
        QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
        QStackedWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
    )
except ImportError as exc:  # pragma: no cover
    raise SystemExit(f"✗ 需要 PySide6（{exc}）；本机应为 PySide6 6.11.2") from exc



# 数据源扫描目录（只要 response 报文与 JSON 快照）。
# ⚠ 只扫**离线样例**与 `responses/live/`（那边 `lover_fetch.prune_live` 只留最近 50 组）：
# 账号 `responses/` 根目录是「每次发包落一对 req/resp」的审计堆，跑了几天就是 1.8 万个 txt，
# 全扫进来会让数据源下拉被一堆没人看的报文塞满，还白花磁盘遍历时间（2026-10-25）。
SEARCH_DIRS = (paths.SAMPLES_DIR, paths.LIVE_DIR)
DEFAULT_SOURCE = (paths.SAMPLES_DIR / "获取所有状态信息" / "未命名文件夹"
                  / "[20154] response_sweet.api.welove520.com_message.txt")

# 数据源有两种：本地 SQLite 快照（`db://current` / `db://<快照号>`）与抓包文件路径。
DB_TARGET = "db://current"
DB_PATH = db_mod.DEFAULT_DB     # 可用 --db 覆盖

AUTO_SYNC_DELAY_MS = 1200   # 启动后自动同步的延迟：先让界面画出来，再后台发包
LANE_TICK_MS = 2000         # 通道调度时钟：2 秒看一眼「数据变了没 / 到点没」（与本地计时开关无关）
RESTOCK_PLANT_MAX_AGE_MS = sp.PLANT_MAX_SNAPSHOT_AGE_MS   # 补货补种的快照时限（与策略层同一个数，
                                                          # 别在这里再写一份 5 分钟）
STARTUP_FRESH_MS = 90_000   # 启动对齐：快照比这还新就**不再发包**，直接用库里的
                            # （关掉再开、切号回来，那份就是刚才取的；再发纯烧配额）


def sync_panel_segments(doc: object, *, log=None,
                        path: Path | str | None = None) -> list[str]:
    """取回新数据后，把「只读落盘面板」的判据一并刷新（宝箱 / 广告 / 签到 / 火车 / 小动物 / 熊猫）。

    这几块页面只读 `checkin_state.json`，而它们只有**真跑一次动作**时才写段：
    在 App 里开掉一个箱子 / 领完广告 / 签个到 / 领完火车奖励，再点「⟳ 获取最新数据」，
    卡片还是老样子（2026-10-20 用户实测：快照里是 `box_id=1` 免费箱，
    页面仍写「要 3 个彩虹币」）。

    2026-10-25 扩容：**凡是判据就在全景里的板块，都必须跟着快照走** —— 火车
    （`msg_type=127`）、小动物（`msg_type=16`）、熊猫（`msg_type=29`）各自也有这个问题，
    而且火车更严重：页面一半读快照、一半读落盘段 → 两份时刻不同 → 「车厢和车厢明细对不上」。

    不在这里做鸟巢 / 市场：它们的数据**不在全景里**（要 `nestlist` / `market/query`
    单独请求），只能由各自通道刷新 —— 页面只读它们自己的段，不会「自相矛盾」。

    每个模块独立 `try`：一个解析坏了不能连累别的，更不能影响看图。
    返回真正有判据的板块名（状态栏/命令行显示用）。`path` 只给自检用（临时文件），
    平时一律写本号真实的 `checkin_state.json`。
    """
    done: list[str] = []
    for label, sync in (("宝箱", fgb.sync_snapshot),
                        ("广告次数", far.sync_snapshot),
                        ("农场签到", fsig.sync_snapshot),
                        ("火车", ftr.sync_snapshot),
                        ("小动物", fnpc.sync_snapshot),
                        ("熊猫侦探社", fpd.sync_snapshot)):
        try:
            segment = sync(doc, path=path)
        except Exception as error:  # noqa: BLE001 —— 同步失败绝不影响看图
            if log is not None:
                log(f"同步{label}判据失败：{type(error).__name__}: {error}")
            continue
        if segment:
            done.append(label)
    return done


def lane_status_after(result: dict) -> tuple[str, str, bool]:
    """通道结果的**最终定性** → `(status, why, need_refresh)`。

    `20003 生产栏位已满，请等待、加速或购买新的栏位！` 是**良性竞争**：别的一条通道
    （或自己在游戏里刚排了一锅）刚好占了这格，不是我们的逻辑错。按失败退避 120 秒起，
    只会让补货白停两分钟（2026-10-18 12:38 实测：订单 12:36:50 占了最后一格，
    补货 12:38 排的鸡饲料/红糖两条全吃 20003）。

    所以：归为 `skipped`（不计连击、不退避），但要取一次数据把厂位状态对齐。
    `20002/20006` 仍然算**失败** —— 那两种是本地库与服务端不同步，走 `looks_desync`
    的强制采集，比悄悄跳过更能暴露问题。
    """
    status = str((result or {}).get("status") or "failed")
    why = str((result or {}).get("why") or "")
    text = " ".join([why] + [str(x) for x in (result or {}).get("errors") or []])
    if status == "failed" and "20003" in text:
        return ("skipped", "厂位刚被占（20003 生产栏位已满）—— 不算失败，下一轮按新状态重排",
                True)
    return status, why, False


def is_server_refusal(result: dict, why: str = "") -> bool:
    """服务端**明确回答**了「不受理」（业务码拒绝）→ 本地库没问题，别为它取数。

    2026-10-19 实测：订单被 `result=20145 订单未到显示时间（这个槽位还没开放）` 拒掉，
    这跟本地状态无关（再取十次也是一样的答案），却触发了一次采集——白烧 1/60 配额。
    判据只认「服务端给了业务码 / 明说未被受理」；但**失步码除外**（20002/20006 也是
    业务码，可它们正是要对齐的那种），纯网络失败、超时也不算。
    """
    text = " ".join([str(why)] + [str(x) for x in (result or {}).get("errors") or []])
    if any(hint in text for hint in ("20002", "20006", "另一半", "同步")):
        return False          # 失步：交给 looks_desync 走「必须取一次」那条路
    return ("result=" in text) or ("未被受理" in text)


COUNTDOWN_REFRESH_MS = 1000     # 「剩余 X 秒」的刷新间隔：**1 秒**（只重算当前页，零发包）
#: 每 N 次倒计时重画才重算一遍操作行（`ops_rows` 要读库，别每秒跑）。
#:
#: ⚠ 2026-11-26 实测（`perf_probe` + cProfile）：`attach_actions()` 一次 **270~305 ms**，
#: 里面是 **366 次 `table_rows`**（N+1 查询）+ 1.5 万次 `json.loads`（每行 `extra` 解一次）。
#: 原来这里写 10 —— 也就是**每 10 秒在主线程上冻 300 毫秒**，
#: 这正是「倒计时每拍 p95 441ms / max 490ms」的来源，也是手感上「一动就卡一下」。
#: 操作行里的计数（「收 N 块」「补货 N 项」）并不是只有这条路会更新：
#: 任何一次数据刷新（约 20 秒一次）都会走 `build_pages(..., ctx)` → `attach_actions`，
#: 所以把兜底间隔放到 60 拍只是「少一次多余的重算」，显示最多滞后一秒级、肉眼无感。
COUNTDOWN_ACTIONS_EVERY = 60
#: 哪些页含「相对时长」文本（`fmt_dur`）→ 必须按墙钟重算，否则会停格。
#: ⚠ 只有**相对量**需要：`fmt_clock`（绝对时刻）的页不用，时间到了它自己就是对的。
#: * fields   ← 作物「还剩」（`plant_time + 配置时长`）
#: * orchard  ← 果树「还剩（HH:MM 熟）」（`produce_start_time + 配置时长`，2026-10-20 拆页后补）
#: * factories← 工厂「还剩多久完工」
#: * orders   ← 订单「还剩多久过期」
#: panda / train / market 走 `fmt_clock`（「13:11 醒」「12:30 刷新」），不在这里。
COUNTDOWN_PAGES = ("fields", "orchard", "factories", "orders")

# ---- 左侧导航（页面列表）的宽度 ----
# 以前是 `setFixedWidth(190)`：页面名 + 角标一旦长一点（「熊猫侦探社   已雇佣 · 睡觉中
# 1 时 49 分」）就被切掉，而且拖不动。现在放在 `QSplitter` 里**可拖动**，宽度记进偏好；
# `0` = 每次按最长的一行自适应（用户没手动拖过就一直是够宽的）。
NAV_MIN_WIDTH = 150         # 再窄就只剩图标位置了，拖动到此为止
NAV_MAX_WIDTH = 560         # 再宽就挤掉内容区，拖动到此为止
NAV_PAD_WIDTH = 34          # 自适应时给滚动条 / 内边距留的余量
NAV_AUTO_MAX_WIDTH = 360    # 自适应封顶：角标很长的页也别把导航撑到半个屏
NAV_SAVE_DELAY_MS = 400     # 拖动时别每像素写一次盘

STALE_FETCH_MIN_MS = 180_000    # 快照过旧触发「补一次采集」的最短间隔（与心跳节流同一档）
# 界面热更新的合并窗口：一次操作会连着写好几张表，逐条刷就是「界面老在闪」。
# 延迟 700ms 收集同批变动；两次重画之间至少隔 2.5 秒（保证最后一次变动一定上屏）。
LANE_RELOAD_DELAY_MS = 700
LANE_RELOAD_MIN_GAP_MS = 2_500
REFRESH_MERGE_MS = 5_000        # 事件驱动采集的合并窗口：同一批失败只取一次
                                # （六条通道同时 20002 时不该发六个包；这不是配额节流）
# 自动跑订单的基础间隔：**一轮只交一单**，所以这个数直接决定「两单之间隔多久」。
# 45 秒是「交单 → 等 10 秒领奖 → 再挑下一单」的实际节奏；再快就不像人点了。
# 没有可跑的单时不会发包（预演先在本地筛），所以 45 秒一次只是读库，不产生流量。
AUTO_ORDER_INTERVAL_MS = 45000
AUTO_ORDER_INTERVAL_MIN_MS = 20000   # 即便手动调参，也不允许低于 20 秒（两单挨太近最容易被看穿）
AUTO_ORDER_INTERVAL_SPREAD = 0.20   # 间隔抖动 ±20%：别让服务端看到「整点刷单」的规律
AUTO_ORDER_MAX_PER_DAY = 0      # 0 = 不设每日轮数上限（2026-10-30 用户拍板：订单一直跑；间隔/退避/互斥仍守）
# 自动喂养：一轮 = 收饲料厂成品 → 喂空闲 → 缺的排产（一锅 3 份，产一次要 300~600 秒）。
# 所以 90 秒一轮足够快：饲料还没产出来时这一轮只会读库、不会重复排产。
AUTO_FEED_INTERVAL_MS = 90000
AUTO_FEED_INTERVAL_SPREAD = 0.20
AUTO_FEED_MAX_PER_DAY = 300
# 自动收工厂成品：成品在队列里躺到被收才入仓，所以「完工即收」是纯收益；
# 90 秒一轮足够（工厂一锅要 300~600 秒，这一轮多数时候只是读库）。
AUTO_FACTORY_INTERVAL_MS = 90000
AUTO_FACTORY_INTERVAL_SPREAD = 0.20
AUTO_FACTORY_MAX_PER_DAY = 300
# （`REFRESH_RETRY_MS` 已随「定时采集」一起删掉：到点不再按 15 分钟去对齐服务端）

ERROR_LOG_PATH = paths.ERROR_LOG_PATH          # 按账号：多开时各写各的 errors.log
ERROR_LOG_MAX_BYTES = 1_000_000                  # 超了就把旧文件转成 errors.log.1


def log_error(where: str, exc: BaseException | str) -> None:
    """把界面上的异常写进 `data/errors.log`（带 traceback）。

    状态行只显示一行「✗ 保存失败：xxx」，真排查还得看栈 —— 之前就是这样把
    「`execute(ctx, action)` 参数顺序写反」藏了半天。写日志本身失败**绝不**再抛
    （磁盘满 / 只读盘也不许把窗口带走）。
    """
    import traceback

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(exc, BaseException):
        body = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    else:
        body = f"{exc}\n"
    try:
        if ERROR_LOG_PATH.exists() and ERROR_LOG_PATH.stat().st_size > ERROR_LOG_MAX_BYTES:
            ERROR_LOG_PATH.replace(ERROR_LOG_PATH.with_name(ERROR_LOG_PATH.name + ".1"))
        with ERROR_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"\n[{stamp}] {where}\n{body}")
    except OSError:
        pass


def resolve_auto_order_interval_ms(value: int | float | None) -> int:
    """把用户给的「两单间隔」夹到合法区间 → 毫秒。

    * `None` / 0 → 默认 45 秒；
    * 低于 20 秒 → 抬到 20 秒（两单挨太近最容易被看出是脚本）；
    * 没有上限（想慢一点是用户自由），但必须是正整数毫秒。
    """
    if not value:
        return AUTO_ORDER_INTERVAL_MS
    return max(AUTO_ORDER_INTERVAL_MIN_MS, int(value))




def open_accounts(accounts: str = "", *, all_accounts: bool = False) -> int:
    """`--accounts a,b` / `--open-all`：每个号起一个独立窗口（多账号同时挂机）。"""
    known = [str(aid) for aid in accounts_mod.accounts()]
    if all_accounts:
        ids = known
    else:
        ids = [part.strip() for part in str(accounts or "").split(",") if part.strip()]
    if not ids:
        print("还没有账号：先在「账号…」里粘贴 access_token 建档，再回来开多窗口。")
        return 2
    bad = [aid for aid in ids if aid not in known]
    if bad:
        print(f"✗ 账号表里没有：{'、'.join(bad)}（现有：{'、'.join(known) or '无'}）")
        return 2
    started: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for aid in ids:
        ok, detail = spawn_account_window(aid)
        if ok:
            started.append(aid)
            print(f"✓ 已打开账号 {aid} 的独立窗口")
        elif "已经在运行" in detail:
            skipped.append(aid)
            print(f"• 账号 {aid} 已经在跑，跳过（{detail}）")
        else:
            failed.append(aid)
            print(f"✗ 账号 {aid} 打开失败：{detail}")
        time.sleep(0.25)          # 错开一点，别让几个进程同时抢 config 文件
    print(f"新开 {len(started)} 个，已在跑 {len(skipped)} 个，失败 {len(failed)} 个"
          f"（共 {len(ids)} 个号）。每个窗口各用各的库、各跑各的通道；关掉窗口就是退出那个号。")
    return 0 if not failed else 1


def pace_reason_for(confirm: bool, reason: str = "", pace_reason: str = "") -> str:
    """把「给人看的原因」翻成节流器认识的 `lover_pace.REASON_*`。

    ★ 这两个东西必须分开：`reason` 是状态行/日志里的中文（"启动自动同步"、
      "补货前对齐地块信息"），`pace_reason` 才是进 `lover_pace.decide()` 的键。

    2026-10-19 实测的坑：只把中文传进去 → 不在 `REASONS` 里 → 静默回落成
    `auto-due` → 「启动对齐」被「额度预算」拦住 —— 启动同步
    永远发不出去，六条通道一起 hold，界面看起来像卡死。

    规则：手点 → `manual`；否则显式给的合法码优先，其次看 `reason` 本身是不是
    合法码（`reason="startup"` 这种调用），都不认才回落 `auto-due`。
    """
    if confirm:
        return pace_mod.REASON_MANUAL
    for candidate in (pace_reason, reason):
        if candidate in pace_mod.REASONS:
            return candidate
    return pace_mod.REASON_AUTO


def startup_retry_delay(decision, retries: int) -> int | None:
    """启动对齐撞上硬配额时，该等多久再补一次；不该补就 `None`。

    硬配额（60 次/小时、1440 次/24 小时）是**唯一**连 `force` 也越不过的闸门 ——
    它不属于「失败」，等一会儿就有额度，所以按 `wait_ms` 排一次补发，
    而不是让通道干等 120 秒闸门超时、拿旧快照去撞 20002。

    只补 3 次、最多等 10 分钟：再久说明不是「刚好用满」，而是配额真被打光了，
    这时候多排几次也是白排，交给下一轮事件触发。
    """
    if int(retries or 0) >= 3:
        return None
    if getattr(decision, "code", "") not in (pace_mod.CODE_QUOTA_HOUR,
                                             pace_mod.CODE_QUOTA_DAY):
        return None
    wait_ms = int(getattr(decision, "wait_ms", 0) or 0)
    if not 0 < wait_ms <= 10 * 60_000:
        return None
    return wait_ms + 1500


# ============================================================================
# 一、格式化小工具（纯函数，无 Qt）
# ============================================================================

























# ============================================================================
# 二、载入（原始 HTTP 报文 / 纯 JSON）
# ============================================================================

def load_document(path: Path) -> tuple[object, dict]:
    """读文件 → (已解析对象, 元信息)。支持 Reqable 原始报文与纯 JSON。"""
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    meta: dict = {"name": path.name, "path": str(path), "size": len(text.encode("utf-8")),
                  "status": "", "date": "", "request": "", "headers": {}}
    body = text
    if text.lstrip().startswith("HTTP/"):
        index = text.find("\n\n")
        head, body = (text[:index], text[index + 2:]) if index >= 0 else (text, "")
        lines = head.split("\n")
        meta["status"] = lines[0].strip()
        for line in lines[1:]:
            key, sep, value = line.partition(":")
            if sep:
                meta["headers"][key.strip()] = value.strip()
        meta["date"] = meta["headers"].get("Date", "")

    decoder = json.JSONDecoder()
    doc: object = None
    for marker in ("{", "["):
        index = body.find(marker)
        while index >= 0:
            try:
                doc, _ = decoder.raw_decode(body[index:])
                break
            except json.JSONDecodeError:
                index = body.find(marker, index + 1)
        if doc is not None:
            break
    if doc is None:
        raise SystemExit(f"✗ 无法从 {path.name} 解析出 JSON")
    return doc, meta


def load_request_meta(path: Path) -> str:
    """同名 `request_*.txt` 存在时，读它的请求行（`POST /v1/game/farm/panorama HTTP/1.1`）。"""
    candidate = path.with_name(path.name.replace("response_", "request_"))
    if not candidate.is_file():
        return ""
    first = candidate.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0].strip()
    return first






def source_label(meta: dict) -> str:
    bits = [meta["name"], meta.get("status") or "", meta.get("date") or ""]
    return " ｜ ".join(bit for bit in bits if bit)


#: `find_sources()` 的缓存：响应目录是自动化**每次发包落 2 个文件**的地方，几天就是
#: 上万个文件；而每次热更新都会重建数据源下拉（`refresh_targets → list_targets →
#: find_sources`）。2026-10-25 实测：1.7 万个文件时 `rglob + 每文件一次 stat` 单次
#: **2.3~3 秒**（在主线程！）—— 这就是「跑几天后界面极其卡顿」的主因。两层治理：
#: ① 扫描本身改 `os.scandir`（Windows 上 mtime 直接来自目录枚举，不再每文件补一次 stat）；
#: ② TTL 2 秒 → 30 秒（新报文落盘后有 `invalidate_sources()` 主动清缓存，不受 TTL 影响）。
#: 缓存键含 `SEARCH_DIRS`，`--account` 换目录不会串。
_SOURCE_CACHE: dict[tuple, tuple[float, list[Path]]] = {}
_SOURCE_CACHE_TTL_MS = 30_000


def invalidate_sources() -> None:
    """取数 / 新建报文后调用：下一次数数据源候选时重新扫盘。"""
    _SOURCE_CACHE.clear()


def find_sources(limit: int = 40) -> list[Path]:
    """扫出可看的抓包文件数据源（response 报文 / JSON），按修改时间倒序。

    结果按 `_SOURCE_CACHE_TTL_MS` 缓存：热更新频率远高于「新报文出现的频率」，
    每次都全树扫盘纯属自找卡顿（2026-10-19 实测 2229 个文件 / 322ms；
    2026-10-25 复测：4 天自动化攒到 1.7 万个文件后涨到 **2.3~3 秒**）。

    扫描用 `os.scandir` 递归而不是 `Path.rglob`：`entry.stat(follow_symlinks=False)`
    在 Windows 上直接取目录枚举带回来的信息（**零额外系统调用**），而 rglob 之后
    再 `p.stat()` 排序，等于对每个文件多跑一次 stat —— 1.7 万文件就是 1.7 万次。
    """
    key = (tuple(str(root) for root in SEARCH_DIRS), int(limit))
    now = time.monotonic()
    hit = _SOURCE_CACHE.get(key)
    if hit is not None and (now - hit[0]) * 1000 < _SOURCE_CACHE_TTL_MS:
        return list(hit[1])
    found: list[tuple[float, Path]] = []          # (mtime, path)，mtime 直接取自目录项
    for root in SEARCH_DIRS:
        if not root.is_dir():
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            name = entry.name.lower()
                            if name.endswith(".json") or (
                                    name.endswith(".txt") and "response" in name):
                                found.append((entry.stat(follow_symlinks=False).st_mtime,
                                              Path(entry.path)))
                        except OSError:        # 单个文件失效不拖垮整次扫描
                            continue
            except OSError:                    # 目录消失/权限，跳过
                continue
    found.sort(key=lambda pair: pair[0], reverse=True)
    result = [path for _mtime, path in found[:limit]]
    _SOURCE_CACHE[key] = (now, result)
    return list(result)


# ============================================================================
# 二、数据源抽象：本地数据库（首选）与抓包文件（并存）
# ============================================================================

_STORE_CACHE: dict[str, db_mod.Store] = {}





def db_target_label(snapshot: dict | None) -> str:
    """数据源下拉里那一行的文案。"""
    if not snapshot:
        return "【数据库】还没有快照 · 点「⟳ 获取最新数据」或「数据库…」导入"
    taken = str(snapshot.get("taken_at") or "")[5:16]
    name = snapshot.get("farm_name") or ""
    return (f"【数据库】快照#{snapshot.get('id')} · {taken} · {snapshot.get('msg_count')} 段"
            + (f" · {name} Lv{snapshot.get('level')} 金币{snapshot.get('gold_coin')}"
               if name else ""))


def list_targets(db_path: Path | str = DB_PATH, limit: int = 40) -> list[tuple[str, str]]:
    """数据源候选：`[(显示文案, 取值)]` —— 数据库排第一（启动就先用它），后面跟抓包文件。"""
    items: list[tuple[str, str]] = []
    store = db_store(db_path)
    if store is not None:
        try:
            items.append((db_target_label(store.current_snapshot()), DB_TARGET))
        except Exception:  # noqa: BLE001
            pass
    items += [(source_label_of(path), str(path)) for path in find_sources(limit)]
    return items


def load_target(value: str | Path, db_path: Path | str = DB_PATH) -> tuple[object, dict]:
    """统一的「取值 → (doc, meta)」入口：数据库快照与抓包文件走同一条路。

    数据库那边返回的 meta 与文件版同构（外加 `from_db`/`snapshot_id`），
    所以下游的 `build_pages` / catalog 完全不关心数据是从哪来的。
    """
    text = str(value)
    if is_db_target(text):
        store = db_store(db_path)
        if store is None:
            raise SystemExit(f"✗ 本地数据库不可用：{db_path}")
        snapshot_id = None if text == DB_TARGET else int(text.split("//", 1)[1])
        return store.load_document(snapshot_id)
    path = Path(text)
    doc, meta = load_document(path)
    meta["request"] = load_request_meta(path)
    meta["from_db"] = False
    return doc, meta


def resolve_target(value: str | Path | None, db_path: Path | str = DB_PATH) -> str:
    """命令行/启动时决定用哪个数据源：显式指定 > 数据库里的快照 > 默认抓包文件。"""
    if value:
        return str(value)
    store = db_store(db_path)
    if store is not None:
        try:
            if not store.empty():
                return DB_TARGET
        except Exception:  # noqa: BLE001
            pass
    return str(resolve_source(None))


# ============================================================================
# 三、规划层：响应 → 声明式页面计划（纯 dict，不碰 Qt）
# ============================================================================

# 提示语气 → 配色（与 desktop_app 的 CHIP_* 同一套色板）








#: 行数达到这个数就**默认折叠**（点标题展开）。2026-10-26 P0：
#: 全站 45 张表里有 15 张 ≥20 行（物品谱系 397、障碍物 200、仓库 173×2、农田 87…），
#: 它们把页面撑成「一屏表格」，而日常根本不需要展开看。显式传 True/False 仍然优先。










def switches(title: str, items: list[dict], note: str = "") -> dict:
    """开关区块：一行复选框（`items=[{key,label,checked,tip}]`），**改了立刻生效并存盘**。

    为什么要有这一块：自动化开关属于「某个板块自己的事」——
    自动收获挂农田页、自动跑订单挂订单页，用户打开那一页就能看见并接管，
    不必去顶部工具条上猜哪个开关管哪块（2026-10-17 用户要求）。
    点击只发 `PageView.action_requested({"toggle": key, "checked": bool})`，
    由 `Dashboard.on_action` 落到对应的开关回调；渲染层不自己写库。
    """
    return {"kind": "switches", "title": title, "items": items, "note": note}


















# ---- 各页规划 --------------------------------------------------------------













def _file_stamp(path: object) -> str:
    """文件的廉价指纹（`mtime_ns:size`）—— 探针每 2 秒一拍，不能每次都解析 JSON。

    读不到（文件还没建）就返回 `"none"`：那也是一种状态，改了自然会变。
    """
    try:
        stat = Path(str(path)).stat()
    except (OSError, ValueError):
        return "none"
    return f"{stat.st_mtime_ns}:{stat.st_size}"


































































#: 左侧导航的**分组顺序**（2026-10-20 起显式定序）。
#:
#: 以前组的先后纯粹由 `PAGE_BUILDERS` 里各页自己的 `group` 字符串「第一次出现的顺序」
#: 决定 —— 于是把「建筑 / 物品谱系」挪个组就得连 `PAGE_BUILDERS` 的位置一起挪，
#: 不然导航里会出现两个「— 农场 —」标题。现在组顺序只认这张表，页在组内的顺序仍认
#: `PAGE_BUILDERS` 的相对顺序（排序是**稳定**的）。
#:
#: * 2026-10-31 用户口径：「其他 / 其余 / 总览」三个板块整组删除 —— 导航只剩
#:   「日常 / 自动化 / 农场 / 经营」，外带「原始」（原始报文是数据层，不算上手页）；
#: * 不认识的组名按出现顺序垫在 `GROUP_ORDER` 之后（不丢页）。
GROUP_ORDER = ("日常", "自动化", "农场", "经营", "原始")

#: 打开窗口时默认停在哪一页（2026-10-20 起不再「谁排第一就开谁」：
#: 总览挪到最后后，若还按 `pages[0]` 打开就会一进去高亮在末尾）。
DEFAULT_PAGE = "fields"

PAGE_BUILDERS = (
    # 「每日想你」不在 panorama 里 —— 它读小程序链路落盘的状态（见 page_checkin）
    ("checkin", page_checkin, ()),
    # 2026-10-26 P1：12 条通道的运行态总表（开关 / 判据 / 上次 / 今日 / 现在为什么不动）
    ("automation", page_automation, ()),
    ("fields", page_fields, (0,)),
    # 2026-10-20：果树 / 花丛从农田页拆出来独立成页（状态 + 收获/复活/砍伐）
    ("orchard", page_orchard, ()),
    ("factories", page_factories, (0,)),
    ("yards", page_yards, (0,)),
    # 2026-10-29：鱼饵工厂 + 熊猫垂钓大师合成「鱼饵垂钓」一页（诱饵档案与海鲜库存只在这页）
    ("fishery", page_fishery, ()),
    # 2026-10-26：仓库拆成两页 —— 谷仓（作物/果树花丛）与货仓（按工厂分组排序）
    ("barn", page_barn, (10,)),
    ("goods", page_goods, (10,)),
    ("orders", page_orders, (4, 2)),
    # 2026-10-20：鸟巢 / 市场 / 小动物 / 火车从「每日想你」页拆出来，进「经营」组
    ("train", page_train, (22,)),
    ("nest", page_nest, ()),
    ("market", page_market, ()),
    ("npc", page_npc, ()),
    ("panda", page_panda, ()),
    # 2026-10-31：神秘商店（每天 20:00 刷新，彩券 / 水晶兑换）
    ("secretshop", page_secret_shop, ()),
    ("kitchen", page_kitchen, (11, 12)),
    # 2026-10-31 用户口径：「其他（障碍物 / 建筑 / 物品谱系 / 任务 / 打卡记录 / 设置）、
    # 其余（段覆盖表）、总览」三个板块整组删除 —— 这些页不再注册，导航里也不再出现
    # 「— 其他 —」「— 其余 —」「— 总览 —」三行标题。补账改走命令行
    # （`python lover_actions.py --run recover.apply --send`），最近操作日志由 `op_log` 台查。
)


#: 「经营」组新拆出来的四页 → 页面顶部操作区：`(标题, checkin_rows 里的 key, 说明)`。
#: 这四个动作行原本挂在「每日想你」页（`checkin_rows()` 返回 9 行），2026-10-20 拆页后
#: 各回各家 —— 数据与按钮在同一页，不用来回跳。
_LANE_PAGE_ACTIONS = {
    "nest": ("农场鸟巢 · 操作", "farm-nest",
             "`gardennest/nestlist` 只读 + `gardennest/collect` 写（body 只有 item_id）。"
             "`currCount>0` 才值得发 collect —— 有几件收几件，不等攒满。"),
    "market": ("农场市场 · 操作", "farm-market",
               "`market/query` 读 5 格货架与 `next_refresh_time`；名单命中才买，"
               "且**金币余额低于下限时一格都不买**（读不到余额也不买，不拿旧数字花钱）。"
               "`buy` 的 `id` 是槽位号，不是 item_id。"),
    "npc": ("小动物找物品 · 操作", "farm-npc",
            "订单池就在全景 `messages[2]`（`msg_type=16`）—— 一轮 1 条只读，不额外查询。"
            "名单内完成、名单外取消；`appear_left_time>0`（还没到场）的单两个接口都回 20095，"
            "所以只动已到场的。`rainbow_coin` 恒 0。"),
    "train": ("农场火车 · 一键", "farm-train",
              "车厢状态：`box_status` 0 未装箱 / 1 已装箱 / 2 可领奖；`train_status` "
              "0 未装满 / 1 已发车 / 2 等待取货。领奖一列一条（`slots=列车:车厢` 逗号拼接），"
              "装箱 `rainbow_coin` 恒 0，缺货本地拦下。⚠ 空名单 = 不限种类（与市场/小动物相反）。"
              "下面「逐车厢操作」是单节颗粒度：一节一行，装货 / 领奖各自一条请求。"),
    "panda": ("熊猫侦探社 · 操作", "farm-panda",
              "状态就在全景 `messages[3]`（`msg_type=29`）—— 一轮 1 条只读，不额外查询。"
              "有结果就 `panda/buy` 买**数量最多**那档（`only_id` 是那一档的 `id`）；"
              "没结果就按目标 `panda/find`（免费）。⚠ 空名单 = **什么都不找**；"
              "`panda/hire` 花彩虹币，只有手动按钮，自动化里一条都不发。"),
    "secretshop": ("神秘商店 · 操作", ("farm-secretshop", "farm-secretshop-list"),
                   "`secretshop` 查内容（只读，带回 `coupon_shop` / `crystal_shop`）、"
                   "`secretshop/buy` 兑换（`type` = 商店号 1 彩券 / 2 水晶，`rainbow_coin` 恒 0）。"
                   "**每天 20:00 刷新**。\n"
                   "判定：`buy_count_left=0`（已兑完）跳过 → 扭蛋券 200005 看它自己的开关 + "
                   "彩券/水晶保底 → 在不在名单 → 够不够钱（按本轮已花逐笔扣）→ 单轮上限。"
                   "名单在「可能刷出的物品」卡片上**直接点**：已在名单 → 点击移出，"
                   "未在名单 → 点击加入（只写本地，不发包）。\n"
                   "下面「逐件兑换」是单件颗粒度：一件一行，够钱才点亮。"),
    "fishery": ("鱼饵垂钓 · 操作", "farm-fishery",
                "周期状态就在全景 `msg_type=104`（`left_time` / `fish_count`）—— 一轮 0 发包。"
                "`left_time=-1` 才能钓，`>0` 表示还要等这么久到下一周期"
                "（`op_time + left_time`，本地可算）。\n"
                "垂钓 = `fishery/fish`（body `fishery_id + seafood_id + rainbow_coin=undefined`），"
                "一次耗 1 份诱饵、10 秒后完工，再用 `factory/harvest` 收；"
                "**渔场只有 1 个槽位**，不收走就排不进第二条。\n"
                "一个周期最多钓 2 次；诱饵低于下限时会在鱼饵厂排产（一锅 1 份）。"),
}


def _read_scope(ctx):
    """`ctx.store` 的一次「读作用域」（同一轮渲染里的重复查询只打一次库）。

    没有库上下文（`--no-db` / 纯文件模式）或老 Store 没有这个方法时，返回空上下文 ——
    调用方不用关心有没有库。
    """
    store = getattr(ctx, "store", None) if ctx is not None else None
    scope = getattr(store, "read_scope", None)
    return scope() if callable(scope) else contextlib.nullcontext()


def attach_actions(item: dict, ctx, *, rows: dict | None = None) -> dict:
    """把操作按钮挂到对应板块页 —— 整段包在一次 `read_scope()` 里。

    ⚠ 2026-11-27：一次 `attach_actions` 实测要发 **366 次 `table_rows`**
    （每次都是「查 current_snapshot + 查表 + 逐行 json.loads」），
    而它们读的是同一份快照、同一批表。开一个读作用域就能把这几百次压成几十次，
    作用域退出即清空，跨线程的写完全不受影响（零陈旧风险）。
    """
    if ctx is None:
        return item
    with _read_scope(ctx):
        return _attach_actions(item, ctx, rows=rows)


def _attach_actions(item: dict, ctx, *, rows: dict | None = None) -> dict:
    """把操作按钮**挂到对应板块页**（2026-10-17 起不再单独做「操作台」页）。

    摆放位置按「打开就能干活」来定：

    * **板块顶部**：「一键」操作（收获全部成熟 / 种满全部空地 / 收完工 / 喂空闲动物）；
    * **板块末尾**：逐条操作（逐块收获/种植、逐厂收/排产/取消、逐栏喂养）——
      行数多，放末尾不至于把数据挤下去；
    * 总览页末尾：补账（crash 兜底）+ 最近操作日志（请求/响应索引，排查用）。

    `ctx` 为 None（`--no-db` / 纯文件模式）时什么都不挂 —— 只读浏览。
    """
    if ctx is None:
        return item
    if rows is None:
        try:
            rows = actions_mod.ops_rows(ctx)
        except Exception:  # noqa: BLE001 —— 读库失败不该让整页挂掉
            return item
    pid = str(item.get("id") or "")
    blocks = item.setdefault("blocks", [])
    head: list[dict] = []
    tail: list[dict] = []

    if pid == "fields":
        head.append(actions("农田操作 · 一键", rows["bulk"]))
        if rows["harvest"]:
            tail.append(actions(
                f"逐块收获（{len(rows['harvest'])} 块成熟）", rows["harvest"]))
        else:
            tail.append(note("逐块收获：当前没有成熟地块。"))
        if rows["plant"]:
            tail.append(actions(
                f"逐块种植（{len(rows['plant'])} 块空地）", rows["plant"]))
        else:
            tail.append(note("逐块种植：当前没有空地。"))
    elif pid == "factories":
        head.append(actions("工厂操作 · 一键收完工", rows["factory"]))
        if rows["factory_rows"]:
            tail.append(actions(
                f"逐厂操作 · 一座厂一张卡片"
                f"（{len({str((row.get('card') or {}).get('key')) for row in rows['factory_rows']})} 座"
                f" · {len(rows['factory_rows'])} 行）",
                rows["factory_rows"]))
        else:
            tail.append(note("逐厂操作：当前快照里没有工厂。"))
    elif pid == "yards":
        head.append(actions("动物操作 · 喂养", rows["animal"]))
        if rows.get("feed_factory") or rows.get("feed_factory_rows"):
            # 2026-10-19 用户要求：饲料厂从「工厂」页搬到养殖页 —— 它是养殖的上游，
            # 收成品和排产都跟「这一轮喂几只」直接相关，隔着两页看很别扭。
            # 放在「逐栏操作」之前：饲料厂区块（卡片/队列/库存）在上，操作紧跟其后，
            # 一眼就是「能喂几只 → 缺几份 → 厂里在产几锅」。
            tail.append(actions(
                "饲料厂（养殖的上游）· 收成品 / 排产", rows.get("feed_factory") or []))
            if rows.get("feed_factory_rows"):
                tail.append(actions(
                    f"饲料厂 · 一座厂一张卡片"
                    f"（{len({str((row.get('card') or {}).get('key')) for row in rows['feed_factory_rows']})} 座"
                    f" · {len(rows['feed_factory_rows'])} 行）",
                    rows["feed_factory_rows"]))
        else:
            tail.append(note("饲料厂：当前快照里没有饲料厂（105001）—— 建好之后再来看队列。"))
        if rows["animal_rows"]:
            tail.append(actions(f"逐栏操作（{len(rows['animal_rows'])} 行）", rows["animal_rows"]))
    elif pid == "orders":
        head.append(actions("订单操作 · 一键", rows["order"]))
        if rows["order_rows"]:
            head.append(actions(
                f"逐单操作（{len(rows['order_rows'])} 行）", rows["order_rows"]))
        else:
            head.append(note("逐单操作：订单板是空的。"))
        if rows.get("order_rules"):
            tail.append(actions("自动删除规则", rows["order_rules"]))
        # 角标用**实时板**口径（比 panorama 里的那份更贴近当前状态）
        try:
            board = actions_mod.order_list(ctx)
            stock = None
            if getattr(ctx, "store", None) is not None:
                stock = order_mod.stock_map(ctx.store)
            finished = sum(1 for order in board if order.finished)
            picks, _notes = order_mod.plan_submit(
                [order for order in board if not order.finished], stock or {},
                max_orders=99)          # 只用于角标统计（真正提交仍然一轮一单）
            badge = f"实时 {len(board)} 单 · 待领奖 {finished} · 可交 {len(picks)}"
            # 每日奖励（2026-10-31）：当日完成单数 + 几档可领（数据来自 msg 226）
            daily = order_mod.daily_of(getattr(ctx, "store", None))
            count = daily.get("order_count")
            ready = order_mod.ready_boxes(daily.get("boxes"), count)
            if count is not None:
                badge += f" · 今日 {int(count)} 单"
            if ready:
                badge += f" · {len(ready)} 档可领"
            item["badge"] = badge
        except Exception:  # noqa: BLE001 —— 角标算不出来不影响页面
            pass
    elif pid == "barn":
        head.append(actions("仓库库存策略 · 一键", rows["warehouse"]))
        # 逐物品清单**不再全塞在这一页**（2026-10-29 用户要求「不要放在同一处」）：
        # 谷仓只留「种植·农田作物」那一段，下面由 `_monitor_blocks` 统一挂。
    elif pid == "checkin":
        # 鸟巢 / 市场 / 小动物 / 火车已拆到「经营」组各自的页里 —— 这一页只留
        # 「每日想你 + 爱情树 + 农场签到 + 宝箱 + 广告」，避免同一行按钮出现在两处。
        keep = {"checkin-punch", "checkin-tree", "farm-signin",
                "farm-giftbox", "farm-ad"}
        rows_here = [row for row in (rows.get("checkin") or [])
                     if str(row.get("key")) in keep]
        head.append(actions(
            "每日想你（打卡）· 一键", rows_here))
    elif pid == "orchard":
        # 2026-10-30 用户口径：「删除果树一棵树一张卡片部分，把所有果树花丛做成逐棵操作
        # 那种每行显示状态（成熟/枯萎/待复活）、剩余生长时间、收获次数，操作也集成在同一块」。
        # 2026-10-31 追加：「按树种类分组，不要按状态分组」—— 一个品种一块（苹果树一块、
        # 芒果树一块…），组内按地上的位置排，状态怎么变都不跳位置。
        # 页面顺序：汇总一行 → 一键 → 各品种一块（每棵/每丛/每箱一行）。全部放 tail，
        # 这样页首那行数字（builder 出的 block）排在最上面，不会夹在操作区中间。
        if rows.get("orchard"):
            tail.append(actions("果园花圃 · 一键", [rows["orchard"]]))
        if rows.get("hive"):
            tail.append(actions("蜂箱 · 一键", [rows["hive"]]))
        groups = (list(rows.get("orchard_groups") or [])
                  + list(rows.get("orchard_bush_groups") or [])
                  + list(rows.get("hive_groups") or []))
        if not groups:
            # 兜底：老口径的平铺列表（`ops_rows()` 被替换/降级时也别把行吞掉）
            for title, row_key in (("果树 · 每棵一行", "orchard_rows"),
                                   ("花丛 · 每丛一行", "orchard_bush_rows"),
                                   ("蜂箱 · 每只一行", "hive_rows")):
                pool = rows.get(row_key) or []
                if pool:
                    groups.append({"title": f"{title}（{len(pool)} 行）", "rows": pool})
        for group in groups:
            tail.append(actions(group["title"], group["rows"]))
        if not groups:
            tail.append(note("逐棵 / 逐箱：当前快照里没有果树 / 花丛 / 蜂箱"
                             "（先「⟳ 获取最新数据」）。"))
    elif pid in _LANE_PAGE_ACTIONS:
        head_title, row_key, head_tip = _LANE_PAGE_ACTIONS[pid]
        # `row_key` 可以是单个 key，也可以是一串（果园花圃页同时挂果树行 + 蜂箱行）
        wanted = {row_key} if isinstance(row_key, str) else set(row_key)
        head.append(actions(head_title, [row for row in (rows.get("checkin") or [])
                                         if str(row.get("key")) in wanted]))
        if pid == "fishery":
            # 逐项监控（3 诱饵 + 3 海鲜）：上下限在这里改，改完自动保存到 `item_policy`。
            # **只在这一页**（2026-10-29 用户要求：谷仓/货仓不再列这 6 件）。
            if rows.get("fishery_rows"):
                tail.append(actions(
                    f"逐项监控 · 诱饵 / 海鲜（{len(rows['fishery_rows'])} 行）",
                    rows["fishery_rows"]))
            else:
                tail.append(note("逐项监控：读不到物品表或垂钓状态。"))
        if pid == "train":
            # 2026-10-31 用户口径：「根据列车和车厢显示状态、需要的产品，添加装货，
            # 领取奖励操作」—— 一列车一块，一节一行（未装箱给「装货」、可领奖给「领取奖励」）。
            groups = list(rows.get("train_groups") or [])
            for group in groups:
                tail.append(actions(group["title"], group["rows"]))
            if not groups:
                tail.append(note("逐车厢操作：库里没有列车 —— 先点「⟳ 获取最新数据」"
                                 "拉一次全景（`msg_type=127.train_list`）。"))
        if pid == "secretshop":
            # 2026-10-31 用户口径：「添加手动、自动兑换功能」—— 自动在顶部那一行，
            # 手动就是这里的**逐件兑换**：一件一行，够钱才点亮。
            offers = list(rows.get("secretshop_offers") or [])
            if offers:
                tail.append(actions(f"逐件兑换 · 商店里的 {len(offers)} 件", offers))
            else:
                tail.append(note("逐件兑换：还没有商店内容 —— 先点「只刷新（不兑换）」"
                                 "拉一次（只读），每天 20:00 刷新。"))
    # 2026-10-31：`overview` 分支已删（总览页整组下线，补账改走命令行
    # `python lover_actions.py --run recover.apply --send`）。

    # 逐项库存监控：**每页只挂自己那几段**（谷仓=作物 / 果园=果树+养蜂 / 养殖=饲料+产物 /
    # 货仓=工厂品+杂物）。分区口径见 `store_policy.MONITOR_PAGE_SCOPES`。
    # 货仓会拆成「一厂一块」（见 `_monitor_blocks`），所以这里是 extend 不是 append。
    tail.extend(_monitor_blocks(rows, pid))

    if head or tail:
        item["blocks"] = head + blocks + tail
    return item


def _monitor_row_item(row: dict) -> int:
    """监控行 → 道具 ID（`policy-<item_id>` 那种；`policy-add` 之类给 0）。"""
    key = str(row.get("key") or "")
    if not key.startswith("policy-") or key == "policy-add":
        return 0
    try:
        return int(key.split("-", 1)[1])
    except (IndexError, ValueError):
        return 0


def _monitor_blocks(rows: dict, page_id: str) -> list[dict]:
    """本页负责的那几段逐物品监控 → 一到多条操作区（没有行就给空列表）。

    为什么按页拆：2026-10-29 用户给了分类表
    （谷仓=种植 / 养殖=饲料+产物 / 果园=果树 / 养蜂=蜂糖 / 货仓=工厂品），
    并要求「不要放在同一处」—— 200 行堆在谷仓页既滚不动，也分不清该去哪一页改。

    为什么货仓还要按厂再拆（2026-10-31）：用户说那 125 行「太乱了」。行序改成
    「工厂建筑 id → 解锁等级 → 道具 ID」之后同厂产物是连着的，但 124 行还是一坨，
    滚起来找不着北 —— 现在**一座厂一块**，标题直接写「糕点铺（105003）· 9 件」，
    和工厂页「一座厂一张卡片」同构；「其它（配置表查不到产线）」单独一块
    （它的「加回监控」下拉也在那一块里）。谷仓 / 果园 / 养殖只有 9~15 行，一块足够。
    """
    groups = sp.MONITOR_PAGE_SCOPES.get(page_id) or ()
    if not groups:
        return []
    bucket = rows.get("monitor") or {}
    if page_id != "goods":
        merged: list[dict] = []
        for key in groups:
            merged += list(bucket.get(key) or [])
        if not merged:
            return []
        label = " + ".join(sp.MONITOR_GROUPS[key] for key in groups)
        return [actions(f"逐项库存监控 · {label}（{len(merged)} 行）", merged)]

    out: list[dict] = []
    for key in groups:
        pool = list(bucket.get(key) or [])
        if not pool:
            continue
        if key != "factory":
            out.append(actions(f"逐项库存监控 · {sp.MONITOR_GROUPS[key]}"
                               f"（{len(pool)} 行）", pool))
            continue
        # 工厂段：按产出它的建筑拆块（桶内顺序已是 `_monitor_sort_key` 排好的，
        # 所以 dict 的插入顺序天然就是建筑 id 升序）。
        chunks: dict[int, list[dict]] = {}
        for row in pool:
            building_id = sp.maker_building(_monitor_row_item(row))[0]
            chunks.setdefault(int(building_id or 0), []).append(row)
        for building_id, chunk in chunks.items():
            if not building_id:
                # 落在工厂段却查不到产线（理论上没有）：不吞掉，单独一块
                out.append(actions(f"逐项库存监控 · 来源未知（{len(chunk)} 行）", chunk))
                continue
            name = sp.maker_building(_monitor_row_item(chunk[0]))[1] or str(building_id)
            out.append(actions(f"逐项库存监控 · {name}（{building_id}）· {len(chunk)} 件",
                               chunk))
    return out


def recent_journal(ctx, limit: int = 10):
    """最近的操作日志（读 `op_log` 索引，不读正文文件）→ `(表格行, 说明)`。"""
    store = getattr(ctx, "store", None)
    if store is None:
        return [], ""
    try:
        rows = store.op_log(limit=limit)
    except Exception:  # noqa: BLE001 —— 老库可能还没这张表
        return [], ""
    if not rows:
        return [], ""
    out = []
    for row in rows:
        flag = "✓" if int(row.get("ok") or 0) == 1 else "✗"
        code = row.get("result_code")
        out.append([s(row.get("id")), s(row.get("at")),
                    s(import_journal_kind(row.get("kind"))),
                    f"{flag} {s(code if code is not None else row.get('http_status'))}",
                    s(row.get("action")), s(row.get("note") or row.get("error"))])
    return out, ("每次发包的请求/响应正文都留在 data/responses/journal/（按天滚动、按条截断），"
                 "这里只列索引；用 `python lover_journal.py --show <编号>` 看原文。")


def import_journal_kind(kind: object) -> str:
    """日志类型 → 中文（拿不到就原样显示）。"""
    try:
        import lover_journal as journal

        return journal.KINDS.get(str(kind), str(kind))
    except Exception:  # noqa: BLE001
        return str(kind)


def build_pages(doc: object, cat, meta: dict, ctx=None) -> list[dict]:
    """响应 → 页面计划（顺序即左侧导航顺序）—— 整轮包在一次 `read_scope()` 里。

    18 页各挂一次操作区，每页都要读同一批表；不开作用域就是 18 × 366 次查询。
    """
    with _read_scope(ctx):
        return _build_pages(doc, cat, meta, ctx=ctx)


def _build_pages(doc: object, cat, meta: dict, ctx=None) -> list[dict]:
    """响应 → 页面计划（顺序即左侧导航顺序）。

    `ctx` 是操作层上下文（`lover_actions.Context`）：给了就把**操作按钮挂到对应板块页**
    （农田/工厂/养殖/订单/火车/鸟巢…），没给（`--no-db` / 纯文件模式）就是纯只读浏览。

    2026-10-31：`PAGE_BUILDERS` 里的第三项（`owns`：这一页读哪几段）不再被使用的
    是「其余 · 段覆盖表」—— 该页连同「其他 / 其余 / 总览」三组一起删了，所以这里
    不再累 `owners`；元组仍保留第三项，作为每页读段的书面记录。
    """
    pages: list[dict] = []
    # 数据区块要读库的地方（养殖页）从 `meta["_ctx"]` 拿连接：不改变 builder 签名，
    # 也不会污染调用方那份 meta（这里是副本）。没有库上下文（--no-db）就退回报文。
    view_meta = dict(meta or {})
    if ctx is not None and getattr(ctx, "store", None) is not None:
        view_meta["_ctx"] = ctx
    # ⚠ `ops_rows(ctx)` 会算**全部**页面的操作行（含 194 行仓库清单、逐厂卡片），
    # 一次约 25ms。以前每页各算一遍（17 页 → 15 次重复），单次 build_pages 白烧
    # 300ms+，表现为「数据一变界面就顿一下」。这里一轮只算一次，各页共用。
    shared_rows = None
    if ctx is not None:
        try:
            shared_rows = actions_mod.ops_rows(ctx)
        except Exception:  # noqa: BLE001 —— 读库失败时退回「每页各试一次」，与旧行为一致
            shared_rows = None
    todo_map = view_meta.get("_todo") or {}
    for _pid, builder, _owns in PAGE_BUILDERS:
        item = builder(doc, cat, view_meta)
        _todo = todo_map.get(item.get("id")) or []
        if _todo:
            # 待办摆最前（模板：状态条 → 待办 → 操作 → 明细），但不改页面既有区块
            item["blocks"].insert(0, todo_block(list(_todo)))
        pages.append(attach_actions(item, ctx, rows=shared_rows))
    # 「原始」组只留原始报文一页（2026-10-31：段覆盖表随「其余」组一起删）
    pages.append(page_raw(doc, cat, meta))
    # 组顺序只认 `GROUP_ORDER`（稳定排序：同组内保持 `PAGE_BUILDERS` 的相对顺序）。
    pages.sort(key=lambda item: group_rank(item.get("group")))
    return pages


def group_rank(group: object) -> int:
    """分组 → 导航里的排位（不认识的组垫在最后，绝不丢页）。"""
    name = str(group or "")
    return GROUP_ORDER.index(name) if name in GROUP_ORDER else len(GROUP_ORDER)


def dump_plan(pages: list[dict]) -> str:
    """页面计划 → 文本（`--dump`，也是「界面规划」的可读产物）。"""
    lines = ["welove520 · 农场自动化 —— 页面规划", ""]
    lines.append("| 分组 | 页面 | 角标 | 区块 |")
    lines.append("|---|---|---|---|")
    for item in pages:
        kinds = Counter(block["kind"] for block in item["blocks"])
        detail = "、".join(f"{name}×{count}" for name, count in kinds.items())
        lines.append(f"| {item['group']} | {item['title']}（{item['id']}） | {item['badge']} | {detail} |")
    lines.append("")
    for item in pages:
        lines += [f"## [{item['group']}] {item['title']} · {item['badge']}", ""]
        for block in item["blocks"]:
            kind = block["kind"]
            if kind == "note":
                lines.append(f"- 说明：{block['text']}")
            elif kind == "card":
                lines.append(f"- 卡片：{block['title']} ｜ {block['sub']}")
            elif kind == "cards":
                lines.append(f"- 卡片墙「{block['title']}」：{len(block['cards'])} 张")
                for entry in block["cards"][:4]:
                    tag = f" [{entry['tag'][0]}]" if entry.get("tag") else ""
                    lines.append(f"    - {entry['title']} ｜ {entry['sub']}{tag}")
                if len(block["cards"]) > 4:
                    lines.append(f"    - …共 {len(block['cards'])} 张")
            elif kind == "table":
                lines.append(f"- 表格「{block['title']}」：{len(block['rows'])} 行 × "
                             f"{len(block['headers'])} 列（表头 {block['headers']}）")
            elif kind == "kv":
                lines.append(f"- 键值表「{block['title']}」：{len(block['pairs'])} 行")
            elif kind == "actions":
                lines.append(f"- 操作区「{block['title']}」：{len(block['rows'])} 行")
                for row in block["rows"][:8]:
                    buttons = "、".join(f"{b['label']}→{b['action']['id']}"
                                       for b in row.get("buttons") or [])
                    lines.append(f"    - {row['caption']} ｜ {buttons}")
                if len(block["rows"]) > 8:
                    lines.append(f"    - …共 {len(block['rows'])} 行")
            elif kind == "raw":
                lines.append(f"- 原始区「{block['title']}」：{len(block['segments'])} 段下拉")
        lines.append("")
    return "\n".join(lines)


# ============================================================================
# 三·五、内容指纹（热更新的判据：指纹一样就不动控件）
# ============================================================================


















#: 「一座对象一张卡片」的外壳（工厂页逐厂操作）：卡片头写名称+队列，里面装这一座的所有按钮。


#: 卡片**里面**的行不再描边（否则卡片 + 行两层框，看着像一堆小盒子套在一起）


#: 行内输入改动后多久自动保存（防抖：连点 spinner 只写一次库）

#: 「纯本地写」且**不需要任何确认**的动作：保存库存策略 / 保存删单规则 / 名单增删。
#: 它们不发包、只写本地库，弹一次框纯属打断（用户明确要求「改完直接保存」）。
SILENT_LOCAL_ACTIONS = {
    "warehouse.policy.save", "warehouse.policy.drop", "warehouse.seed",
    "order.rule.save", "order.blacklist.add", "order.blacklist.remove",
    # 市场名单 / 金币下限：只写本号 market_watch.json，不发包（改完自动保存）
    "farm.market.keep", "farm.market.watch",
    # 小动物订单名单：只写本号 npc_order_watch.json，不发包（改完自动保存）
    "farm.npc.watch",
    # 火车装箱名单：只写本号 train_watch.json，不发包（改完自动保存）
    "farm.train.watch",
    # 熊猫寻找名单 / 目标物品：只写本号 panda_watch.json，不发包（改完自动保存）
    "farm.panda.watch",
    # 神秘商店名单 / 扭蛋券开关与保底：只写本号 secretshop_watch.json，不发包
    "farm.secretshop.watch", "farm.secretshop.floors",
}











BLOCK_BUILDERS = {"cards": _make_cards, "card": _make_card, "table": _make_table,
                  "kv": _make_kv, "raw": _make_raw, "note": _make_note,
                  "actions": _make_actions, "switches": _make_switches}










def render_page(item: dict) -> QWidget:
    """页面计划 → 控件（= `PageView`，保留旧名字给截图/自检用）。"""
    return PageView(item)






class FetchWorker(QThread):
    """后台发包线程：一次 `fetch()` → 成功带 `FetchResult`、失败带人话字符串。

    Qt 的信号槽在 `run()` 里 emit，主线程只负责刷新界面 —— 网络卡顿时窗口不假死。
    **单发不重试**：异常一律转成 fail 信号，绝不在后台悄悄重发。
    """

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, token: str | None = None, fv: str | None = None,
                 timeout: float = fetch_mod.DEFAULT_TIMEOUT, use_proxy: bool = False,
                 reason: str = pace_mod.REASON_MANUAL, force: bool = False, parent=None):
        super().__init__(parent)
        self.token = token
        self.fv = fv
        self.timeout = timeout
        self.use_proxy = use_proxy
        self.reason = reason
        self.force = bool(force)

    def run(self) -> None:  # noqa: D102 —— QThread 入口
        try:
            result = fetch_mod.fetch(token=self.token, fv=self.fv, timeout=self.timeout,
                                     use_proxy=self.use_proxy,
                                     pace_reason=self.reason, force=self.force)
        except SystemExit as exc:                       # 凭证缺失等「带指引的退出」
            self.failed.emit(str(exc).strip())
            return
        except Exception as exc:  # noqa: BLE001 —— 网络层什么都可能抛
            self.failed.emit(f"请求失败：{type(exc).__name__}: {exc}")
            return
        if not result.ok:
            self.failed.emit(result.error or "请求失败")
            return
        self.succeeded.emit(result)














class ActionWorker(QThread):
    """后台执行一次写操作：**预演已经在主线程算完**，这里只负责发包 + 回写。

    与 `FetchWorker` 同一套纪律：信号在 `run()` 里 emit，主线程只负责显示；
    网络慢时窗口不假死。`lover_actions.execute` 里逐条 verify → send → 回写，
    失败即停、绝不重试 —— 这里不做任何补救性重发。
    """

    progress = Signal(str)
    succeeded = Signal(object)      # Outcome
    failed = Signal(str)

    def __init__(self, preview, ctx, *, delay: float | None = None,
                 timeout: float | None = None, parent=None):
        super().__init__(parent)
        self.preview = preview
        self.ctx = ctx
        self.delay = delay
        self.timeout = timeout

    def run(self) -> None:  # noqa: D102 —— QThread 入口
        try:
            outcome = actions_mod.execute(self.preview, self.ctx, sink=self.progress.emit,
                                          delay=self.delay, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 —— 后台线程里什么都可能抛，转成人话
            log_error(f"ActionWorker({self.preview.action.get('id')})", exc)
            self.failed.emit(f"{type(exc).__name__}: {exc}（详见 data/errors.log）")
            return
        self.succeeded.emit(outcome)


class LaneWorker(QThread):
    """**一条任务通道跑一轮** —— 一条通道一条线程，彼此并行、互不堵车。

    与 `ActionWorker` 的区别（这不是重复实现，是两个用途）：

    * `ActionWorker` 是「**用户手点的那一下**」：全窗口只有一条，跑的时候 `_acting=True`，
      界面按钮全灰、结果弹框；
    * `LaneWorker` 是「**定时自动跑的某一件事**」：每件事一条，各自开自己的 SQLite 连接
      （`lover_lanes.run_round`），跑完只写状态行 + 就地刷新，**不弹框、不挡别的通道**。

    2026-10-17 之前所有自动化共用一条心跳 + 一个 `_acting`：收工厂要发 5 条请求，
    这几秒里农田熟了也收不了 —— 用户看到的就是「自动化好像没在动」。
    """

    round_done = Signal(str, object)      # (通道 key, lover_lanes.run_round 的结果 dict)

    def __init__(self, spec, build, *, db_path: Path | str, token: str | None = None,
                 fv: str | None = None, timeout: float | None = None, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.build = build
        self.db_path = Path(db_path)
        self.token = token
        self.fv = fv
        self.timeout = timeout

    def run(self) -> None:  # noqa: D102 —— QThread 入口
        try:
            result = lanes_mod.run_round(self.db_path, self.spec, self.build,
                                         token=self.token, fv=self.fv,
                                         timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 —— 线程里什么都能抛，兜住转成人话
            log_error(f"LaneWorker({self.spec.key})", exc)
            result = {"status": "failed", "why": f"{type(exc).__name__}: {exc}",
                      "lines": [], "errors": [str(exc)], "requests": 0, "info": {}}
        try:
            self.round_done.emit(self.spec.key, result)
        except RuntimeError:      # 窗口已关、信号对象没了 —— 静默即可
            pass


class Dashboard(QMainWindow):
    """主窗口：左侧分组导航 + 右侧分页。"""

    def __init__(self, target: str, pages: list[dict], meta: dict,
                 fetch_timeout: float = fetch_mod.DEFAULT_TIMEOUT, use_proxy: bool = False,
                 db_path: Path | str = DB_PATH, auto_sync: bool = False,
                 auto_refresh: bool | None = None, watch_interval_ms: int = WATCH_INTERVAL_MS,
                 action_ctx=None, confirm_actions: bool | None = None,
                 tick_sync: bool | None = None, tick_interval_ms: int = TICK_INTERVAL_MS,
                 countdown_refresh: bool = True,
                 pace_policy=None, force_refresh: bool = False,
                 auto_harvest: bool | None = None, auto_policy=None,
                 auto_orders: bool | None = None, auto_order_interval_ms: int | None = None,
                 auto_feed: bool | None = None, auto_factory: bool | None = None,
                 auto_restock: bool | None = None, auto_sell: bool | None = None,
                 auto_checkin: bool | None = None, auto_nest: bool | None = None,
                 auto_market: bool | None = None, auto_npc: bool | None = None,
                 auto_train: bool | None = None, auto_panda: bool | None = None,
                 auto_hive: bool | None = None, auto_fishery: bool | None = None,
                 auto_secret_shop: bool | None = None,
                 auto_giftbox: bool | None = None, auto_ad: bool | None = None,
                 nav_width: int | None = None,
                 persist_prefs: bool = True, prefs_path: Path | str | None = None):
        super().__init__()
        # 界面开关的**记忆**：None = 「没显式指定，按上次保存的选择来」。
        # 自检传 `persist_prefs=False`，既不会被真机偏好影响，也绝不反写。
        self._persist_prefs = bool(persist_prefs)
        self._prefs_path = Path(prefs_path) if prefs_path is not None else paths.UI_PREFS_PATH
        self._prefs = (ui_prefs.load(self._prefs_path) if self._persist_prefs
                       else dict(ui_prefs.DEFAULTS))

        def pick(explicit: bool | None, key: str) -> bool:
            return bool(self._prefs.get(key)) if explicit is None else bool(explicit)

        def clamp_nav(width: object) -> int:
            """导航宽度落到 [NAV_MIN_WIDTH, NAV_MAX_WIDTH]；`0` 表示「自适应」。"""
            try:
                number = int(width)         # type: ignore[arg-type]
            except (TypeError, ValueError):
                return 0
            if number <= 0:
                return 0                     # 0 = 自适应，不是「拖到 0 宽」
            return max(NAV_MIN_WIDTH, min(NAV_MAX_WIDTH, number))

        self.pages = pages
        self.meta = meta
        self.db_path = Path(db_path)
        self.fetch_timeout = float(fetch_timeout)
        self.use_proxy = bool(use_proxy)
        self.auto_sync = bool(auto_sync)
        self.auto_refresh = pick(auto_refresh, "auto_refresh")
        self.confirm_actions = pick(confirm_actions, "confirm_actions")
        # 左侧导航宽度：`None` = 按上次拖的；`0` = 自适应到最长的一行（见 `fit_nav_width`）
        self.nav_width = clamp_nav(self._prefs.get("nav_width") if nav_width is None
                                   else nav_width)
        self._nav_save_timer: QTimer | None = None   # 拖动结束后防抖落盘，`_ensure_...` 里建
        self.tick_sync = pick(tick_sync, "tick_sync")
        # 界面倒计时（「还剩 X」）**不跟 tick_sync 走**：那个开关管的是「自动化要不要按
        # 本地推算去收」（会发包）。界面数字要不要跟着墙钟走是另一件事 —— 它零发包、
        # 零读库，混在一起就会「一关本地计时，农田/果树就停格」。默认恒开，`--no-countdown` 排查用。
        self.countdown_refresh = bool(countdown_refresh)
        self.pace_policy = pace_policy or pace_mod.DEFAULT_POLICY
        self.force_refresh = bool(force_refresh)   # 人工强制：只跳过间隔/退避，不跳配额
        # 自动化**总开关**（顶部按钮）：默认开 = 各通道按各自页上的开关照常跑；
        # 关了以后 `lane_enabled()` 一律 False —— 所有通道都不再起新一轮（已在跑的
        # 这轮会跑完），分开关原样保留，恢复时不用一个个重新勾。
        self.auto_master = bool(self._prefs.get("auto_master", True))
        self.auto_harvest = pick(auto_harvest, "auto_harvest")   # 农田自动收获（成熟即收）
        # 蜂箱自动收蜂糖（2026-10-29）：**默认开** —— 满箱（100）才能收，这是用户确认的
        # 服务端条件；收蜜是纯收益（不花原料、不占厂位），而且箱满了蜜蜂就停工。
        # ⚠ 默认值与 `pick()` 反着来（它缺省 False），所以这里单独取。
        self.auto_hive = (bool(self._prefs.get("auto_hive", True))
                          if auto_hive is None else bool(auto_hive))
        # 鱼饵垂钓（2026-10-29）：**默认开** —— 垂钓只是把已有的诱饵变成海鲜，
        # 不花金币也不算不可逆；不收的话渔场槽位一直空着（诱饵白攒）。
        # 它仍受三道限制：周期（服务端 `left_time`）、诱饵库存、鱼饵厂槽位。
        self.auto_fishery = pick(auto_fishery, "auto_fishery")
        self.auto_policy = auto_policy or auto_mod.DEFAULT_POLICY
        # 自动跑订单：**默认关** —— 它会扣仓库里的货（自动收获是纯收益，订单不是），
        # 要让用户明确点头才开；开了之后也守住「最短 20 秒一轮 + 每日轮次上限」。
        self.auto_orders = pick(auto_orders, "auto_orders")
        # 两单之间的节奏由它决定（一轮只交一单）：默认 45 秒，命令行可调，但不许低于 20 秒
        self.auto_order_interval_ms = resolve_auto_order_interval_ms(auto_order_interval_ms)
        # 自动喂养：**默认关** —— 它会真的花饲料/原料（等于替用户决定「这些作物拿去喂鸡」）。
        # 一轮 = 收饲料厂成品 → 喂空闲 → 缺的排产（一锅 3 份）；节奏比订单慢，90 秒够用。
        self.auto_feed = pick(auto_feed, "auto_feed")
        # 自动收工厂成品：**默认开** —— 完工的成品躺在队列里不会自己进仓库，
        # 收它是纯收益（不花原料、不给服务端添负担），所以和农田自动收获一个默认值。
        # 货仓满时走「软退避 60 秒 + 不累计失败连击」，清完库存下一轮就恢复。
        self.auto_factory = pick(auto_factory, "auto_factory")
        self._auto_factory_full_until = 0     # 货仓满导致的软冷却（毫秒时刻）
        self._auto_factory_fail_code = ""
        # 库存监控的自动生产 / 自动出售：**默认关** —— 一个花原料、一个卖库存，
        # 都得用户自己点头。之前这两个开关只有「逐物品策略」里的勾，没有调度入口，
        # 开了也不会自己动（用户反馈「完全是无效的状态」）—— 现在各给一条通道。
        self.auto_restock = pick(auto_restock, "auto_restock")
        self.auto_sell = pick(auto_sell, "auto_sell")
        # 每日想你（打卡）：**默认开** —— 一天一条只读+一条写请求，纯收益、不花资源；
        # 但它走的是小程序链路（mp.welove520.com），与农场数据无关，所以单独一条通道。
        self.auto_checkin = pick(auto_checkin, "auto_checkin")
        # 鸟巢自动刷新：**默认开** —— 每 30 分钟拉一次 nestlist、把有存量的巢收掉。
        # `collect` 不花任何货币（body 里只有 item_id），所以是纯收益；
        # 但它仍会真发包，节奏由 `lover_lanes` 的 time_driven 通道控住（30 分钟/轮）。
        self.auto_nest = pick(auto_nest, "auto_nest")
        # 市场：**默认开** —— 到服务端给的刷新点才查一次、按名单买。
        # 名单是显式授权（空名单 = 一格都不买）+ 金币下限兜底 + 读不到余额就不买，
        # 所以它不像「订单/喂养」那样必须手动点头。
        self.auto_market = pick(auto_market, "auto_market")
        # 小动物订单：**默认开** —— 名单内完成（收益）、名单外取消（腾槽）。
        # 名单空 = 一单都不动（显式授权），且只动已到场的单（未到场服务端回 20095）。
        self.auto_npc = pick(auto_npc, "auto_npc")
        # 火车：**默认开** —— 领奖纯收益；装箱本来就是火车玩法的唯一目的。
        # 三道闸：① 领过奖的列车本轮不再装箱（服务端已换新需求）；
        # ② 缺货本地拦下（绝不花彩虹币补齐）；③ 名单为空=不限种类，填了只装名单里的。
        self.auto_train = pick(auto_train, "auto_train")
        # 熊猫侦探社：**默认开** —— 找物免费，买哪一档由 `plan_buy()` 挡（限价 + 金币余额），
        # 名单空 = 什么都不找（显式授权）；`panda/hire` 花彩虹币，自动化里一条都不发。
        # 「两小时间隔」不是 find 的冷却，是**买完之后要睡**：每轮读服务端 `sleep_left_time`
        # 算醒来的绝对时刻，醒之前不动（探针说清「还差多久」）。
        self.auto_panda = pick(auto_panda, "auto_panda")
        # 神秘商店：**默认开** —— 每天 20:00 刷新后按名单 + 扭蛋券保底兑换。
        # 三道本地闸：已兑完不换、货币不够不换、低于保底不换扭蛋券；
        # `rainbow_coin` 恒 0（绝不花彩虹币补差价）。
        self.auto_secret_shop = pick(auto_secret_shop, "auto_secret_shop")
        # 农场宝箱：**默认开** —— 只开 `cost_rainbow_coin=0` 的免费箱，纯收益、不花资源；
        # 要花彩虹币的箱子 `auto_open()` 连尝试请求都不发。判据（`msg_type=2.gift_box`）
        # 每次取数都由 `sync_snapshot` 刷新进 `checkin_state.json`，探针 0 发包就判得出
        # 「现在场上有没有免费箱」，所以是**条件驱动 + 时间兜底**，不是死等固定间隔。
        self.auto_giftbox = pick(auto_giftbox, "auto_giftbox")
        # 广告奖励：**默认关** —— 领奖是纯收益，但服务端不校验 `play_id`，本质是
        # 「跳过广告直接领」，次数与奖励仍在服务端留痕。有平台风险的开关默认关，
        # 必须用户自己在打卡页点开（点过一次就按账号记住）。
        self.auto_ad = pick(auto_ad, "auto_ad")
        # 通道板：每条通道自己的运行态（上一轮 / 今日轮数 / 连续失败 / 退避 / 在跑）。
        # 订单通道的间隔是命令行可调的（默认 45 秒），所以这里按当前配置生成一份 spec。
        import dataclasses as _dc

        self.lanes = lanes_mod.Board(specs=tuple(
            _dc.replace(spec, interval_ms=self.auto_order_interval_ms,
                        spread=AUTO_ORDER_INTERVAL_SPREAD,
                        # 每日轮次上限**以这里为准**（2026-10-25 修过「界面 200 /
                        # LANES 40 不一致」）；2026-10-30 起是 **0 = 不限**：
                        # 用户拍板「自动化订单也不设定上限，一直跑」。
                        max_per_day=AUTO_ORDER_MAX_PER_DAY)
            if spec.key == "orders" else spec
            for spec in lanes_mod.LANES))
        self._lane_threads: dict[str, LaneWorker] = {}
        self._lane_reasons: dict[str, str] = {}     # 最近一次「为什么没跑」（状态表用）
        self._lane_log_writes = 0                   # 通道流水写了几行（每 500 行复查一次大小）
        # 打卡探针的缓存：(状态文件指纹, 状态 dict)。心跳 2 秒一拍，不能每次都读 JSON。
        self._checkin_probe: tuple[str, dict] = ("", {})
        # 鸟巢探针的缓存：(状态文件指纹, farm_nest 段)。同上，心跳 2 秒一拍不能每次读 JSON。
        self._nest_probe: tuple[str, dict] = ("", {})
        # 市场探针的缓存：(状态文件指纹, farm_market 段)。同上。
        self._market_probe: tuple[str, dict] = ("", {})
        # 小动物订单探针的缓存：(状态文件指纹, farm_npc 段)。同上。
        self._npc_probe: tuple[str, dict] = ("", {})
        # 火车探针的缓存：(状态文件指纹, farm_train 段)。同上。
        self._train_probe: tuple[str, dict] = ("", {})
        # 熊猫侦探社探针的缓存：(状态文件指纹 + 名单文件指纹, farm_panda 段, panda_watch)。
        # 名单也在这里缓存 —— 它跟状态文件不是同一个文件，改名单不会改指纹。
        self._panda_probe: tuple[str, dict, dict] = ("", {}, {})
        self._lane_reload_at = 0                    # 合并刷新的时刻（多条通道同时结束）
        self._lane_reload_timer: QTimer | None = None
        self._countdown_at = 0                     # 上次「倒计时重画」的时刻（毫秒）
        # ⚠ 这里必须区分「谁发起的」：早些时候只有一个 `_auto_pending` 布尔值，
        # 于是**自动跑订单失败也会被记成「自动收获失败」**，连累收获进入 30 分钟冷却 ——
        # 表现就是「农田有成熟作物却一直不收」。现在用 `_auto_kind` 记来源。
        self._auto_kind = ""                       # "" | "harvest" | "order"
        self._auto_rounds = 0                      # 本次会话自动收了几轮（状态栏展示）
        self._last_harvest_gate = None             # 上一次自动收获闸门结论（判「该不该先取数据」）
        self._full_probes = 0                      # 仓库满时「探一下腾出空间没有」的连续次数（递退避）
        self._full_gate_text = ""                  # 上一次写进状态行的「仓库满」文案（避免每 5 秒重写）
        self._countdown_ticks = 0                  # 倒计时重画计数（每 10 次才重算操作行）
        self._tick_info: dict = {}
        self._fetching = False
        self._fetch_auto = False          # 这次取数是不是自动触发（失败不弹模态框）
        self._acting = False
        self._closing = False                    # 窗口正在关：通道收尾别再刷新界面
        self._auto_attempted = False
        # 启动同步闸门：第一轮同步没结束前，**所有写通道都不许动**。
        # 2026-10-19 实测：通道 09:10:49 起跑、同步 09:10:57 才落库，8 秒里
        # 收获/喂养拿的是 10 分钟前的快照 → 20002「另一半已经用掉了」，
        # 两条通道各吃 120 秒退避 —— 启动后第一件事不是干活，是先把数据对齐。
        self._sync_started_ms = int(time.time() * 1000)
        self._first_sync_at = 0
        self._first_sync_ok = False
        self._startup_retries = 0        # 启动对齐撞上硬配额时的「额度恢复后补一次」次数
        self._quota_block_until = 0      # 硬配额用满 → 到这个时刻前，事件采集静默等待
        self._quota_retry_scheduled = False
        self._worker: FetchWorker | None = None
        self._action_worker: ActionWorker | None = None
        self._action_lines: list[str] = []
        self._pending_local: list = []            # 发包期间攒下的静默本地写（做完再补）
        self._action_ctx = action_ctx
        self._views: dict[str, PageView] = {}    # 页 id → 活着的页面控件（热更新就靠它）
        self._page_rows: dict[str, int] = {}     # 页 id → 左侧导航行号
        self._target = str(target)
        self._reload_count = 0
        self._last_reload = ""
        self._tick_count = 0                     # 本地计时驱动的重画次数（供状态栏展示）
        self.setWindowTitle(f"{paths.APP_TITLE}（v{paths.APP_VERSION}）")
        self.resize(1280, 840)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        top = QHBoxLayout()
        title = QLabel(f"{paths.APP_TITLE}")
        title.setFont(QFont(self.font().family(), 15, QFont.Bold))
        top.addWidget(title)
        # 自动化**总控**：一键停/启全部通道（分开关在各自页面里，原样保留）。
        # 放在标题旁边最显眼的位置 —— 「先停止一切」是排查/手动操作时的第一诉求。
        self.btn_master = QPushButton()
        self.btn_master.setCursor(Qt.PointingHandCursor)
        self.btn_master.setToolTip(
            "自动化总开关：点了在「停止全部」和「启动全部」之间切换（按本账号记住）。\n"
            "· 停止：所有自动化通道**不再起新一轮**（正在跑的这一轮会跑完，不能中途掐线程）；\n"
            "· 各页上的分开关（自动收获/订单/喂养…）保持原样，恢复后原样生效；\n"
            "· 手动按钮（收获/喂养/提交…）不受影响，想手动就手动。")
        self.btn_master.clicked.connect(self.on_master_toggled)
        top.addWidget(self.btn_master)
        self._style_master_button()
        top.addStretch(1)
        # 账号/凭证/数据源标签：跟下面的消息栏一个毛病 —— 不换行 QLabel 会把
        # minimumSizeHint 撑宽（实测 516+420+942px），快照标签一变整窗跟着抖。
        # 统一换成「超宽省略 + 全文 tooltip」的 ElidedLabel / 裁剪下拉。
        self.lbl_account = ElidedLabel("")
        self.lbl_account.setStyleSheet("color:#888;")
        top.addWidget(self.lbl_account)
        self.lbl_cred = ElidedLabel("")
        self.lbl_cred.setStyleSheet("color:#888;")
        top.addWidget(self.lbl_cred)
        self.cmb_source = QComboBox()
        self.cmb_source.setMinimumWidth(340)
        # 快照标签（带时间/段数）一变，按内容自适应会把下拉撑到 900+px → 整窗抖。
        # 改成按「28 个字符」估宽：显示层自己裁剪，tooltip 仍有完整标签。
        self.cmb_source.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_source.setMinimumContentsLength(28)
        for label, value in list_targets(self.db_path):
            self.cmb_source.addItem(label, value)
        index = self.cmb_source.findData(str(target))
        if index < 0:
            self.cmb_source.insertItem(0, source_option_label(str(target), self.db_path), str(target))
            index = 0
        self.cmb_source.setCurrentIndex(index)
        self.cmb_source.currentIndexChanged.connect(self.on_source_changed)
        top.addWidget(self.cmb_source)
        self.btn_fetch = QPushButton("⟳ 获取最新数据")
        self.btn_fetch.setToolTip(
            "向服务器发一次 POST /v1/game/farm/panorama 取回最新状态（单发、不重试），\n"
            "并把结果写进本地数据库 data/lover.sqlite3，然后刷新看板。\n"
            "发送前会弹出请求原文让你确认。")
        self.btn_fetch.clicked.connect(self.on_fetch_clicked)
        top.addWidget(self.btn_fetch)
        self.btn_accounts = QPushButton("账号…")
        self.btn_accounts.setToolTip(
            "多账号：一个号一套独立数据库。\n"
            f"目录：{paths.DATA_DIR / 'accounts'}\\<账号ID>\\lover.sqlite3\n"
            "可以在这里粘 token 建号、切换（切换会重启看板）。")
        self.btn_accounts.clicked.connect(self.on_accounts)
        top.addWidget(self.btn_accounts)
        # 2026-10-26 P0：配置类四个按钮（打开文件 / 重新加载 / 数据库 / 凭证）收进「⋯」。
        # 它们一天点不到一次，却常年占着第一行 —— 用户说「顶部太乱」主要指这里。
        # 保留 self.btn_* 这些名字（指向 QAction），外部代码/自检照旧能引用。
        self.btn_more = QToolButton()
        self.btn_more.setText("⋯")
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.setToolTip("更多：打开文件 / 重新加载 / 数据库 / 凭证")
        self.btn_more.setPopupMode(QToolButton.InstantPopup)
        self.btn_more.setStyleSheet(
            "QToolButton{color:#2F2F36;font-size:15px;font-weight:600;padding:2px 8px;"
            "border:1px solid #D8D8DC;border-radius:4px;}"
            "QToolButton:hover{background:#F1F1F4;}"
            "QToolButton::menu-indicator{image:none;width:0;}")
        more_menu = QMenu(self.btn_more)
        self.btn_open = more_menu.addAction("打开文件…")
        self.btn_open.setToolTip("打开一份抓包报文 / JSON 作为数据源（临时看，不写库）")
        self.btn_open.triggered.connect(self.on_open)
        self.btn_reload = more_menu.addAction("重新加载")
        self.btn_reload.setToolTip("按当前数据源重建整窗（热更新卡住时的兜底）")
        self.btn_reload.triggered.connect(self.on_reload)
        more_menu.addSeparator()
        self.btn_db = more_menu.addAction("数据库…")
        self.btn_db.setToolTip(f"本地数据库：{self.db_path}\n"
                               "启动时读它、取回数据后写它；可在这里看统计/导入/整理。")
        self.btn_db.triggered.connect(self.on_database)
        self.btn_cred = more_menu.addAction("凭证…")
        self.btn_cred.setToolTip("填写 / 清除本机保存的 access_token（只写 credentials.local.json）")
        self.btn_cred.triggered.connect(self.on_credentials)
        self.btn_more.setMenu(more_menu)
        top.addWidget(self.btn_more)
        root.addLayout(top)

        self.chk_sync = QCheckBox("启动时自动获取最新数据并更新数据库")
        self.chk_sync.setChecked(self.auto_sync)
        self.chk_sync.setToolTip("打开开关后：启动 1 秒后自动向服务器发一次请求（单发、不重试），\n"
                                 "成功后写入数据库；没有凭证时会跳过并提示。")
        self.chk_auto = QCheckBox("数据变动时自动刷新界面（热更新）")
        self.chk_auto.setChecked(self.auto_refresh)
        self.chk_auto.setToolTip(
            f"每 {int(watch_interval_ms)} ms 看一眼数据源的指纹（数据库的 mtime/大小）：\n"
            "一变就把新数据**就地**刷进当前界面 —— 保留你正在看的页、滚动位置、\n"
            "表格选择与原始段的选中项，不会像重开程序那样整窗重建。\n"
            "别的脚本写库也算（例如收获脚本回写后，看板会自己变成空地状态）。")
        self.chk_auto.toggled.connect(self.on_auto_refresh_toggled)
        self.chk_tick = QCheckBox("本地计时：到点自动对齐一次（不发包）")
        self.chk_tick.setChecked(self.tick_sync)
        self.chk_tick.setToolTip(
            "开（默认）：本地秒级推算「农田成熟 / 工厂完工 / 动物产出」的时刻 ——\n"
            "  · 到点**就地重画**（只读本地库，零发包，界面立刻显示「可收」）；\n"
            "  · **不再定时取数**：采集只发生在「操作失败」或「服务器与本机状态对不上」时。\n"
            "关掉：连本地重画也停，只有你手动刷新界面。")
        self.chk_tick.toggled.connect(self.on_tick_toggled)
        # 自动收获 / 自动跑订单的开关**不在顶部**：它们是各自板块的事
        # （农田页 / 订单页各挂一个「自动化」开关块，见 `_auto_switch_block`），
        # 这样「打开哪一页就管哪一页」，不用在顶部猜哪个开关管哪块。
        self.chk_confirm = QCheckBox("写操作发送前弹确认")
        self.chk_confirm.setChecked(self.confirm_actions)
        self.chk_confirm.setToolTip(
            "开着（默认）：点操作按钮先看预演，确认后才发 —— 与命令行脚本一样「默认 dry-run」。\n"
            "关掉：点一下就发（前置校验仍然一定先跑，不过就一条都不发）。")
        self.chk_confirm.toggled.connect(self.on_confirm_toggled)
        self.lbl_watch = ElidedLabel("")
        self.lbl_watch.setStyleSheet("color:#888;font-size:11px;")
        switches = QHBoxLayout()
        switches.setSpacing(16)
        switches.addWidget(self.chk_sync)
        switches.addWidget(self.chk_auto)
        switches.addWidget(self.chk_tick)
        switches.addWidget(self.chk_confirm)
        switches.addWidget(self.lbl_watch)
        switches.addStretch(1)
        root.addLayout(switches)

        self.lbl_tick = ElidedLabel("")
        self.lbl_tick.setStyleSheet("color:#4b5563;font-size:11px;")
        self.lbl_tick.setToolTip("本地计时：农田成熟 / 工厂完工 / 动物产出的倒计时，以及采集频率配额")
        root.addWidget(self.lbl_tick)

        self.lbl_message = ElidedLabel("")
        self.lbl_message.setStyleSheet("color:#185FA5;")
        root.addWidget(self.lbl_message)

        # 左侧导航放在 QSplitter 里**可拖动**（2026-10-20：以前是 setFixedWidth(190)，
        # 「熊猫侦探社   已雇佣 · 睡觉中 1 时 49 分」这种长角标直接切掉，且拖不动）。
        # 拖动后的宽度记进偏好；从没拖过（`nav_width == 0`）就按最长的一行自适应。
        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("nav_splitter")
        splitter.setChildrenCollapsible(False)      # 别被拖成 0 宽（再拖回来很费劲）
        splitter.setHandleWidth(6)                  # 抓手宽一点，好拖
        self.nav = QListWidget()
        self.nav.setMinimumWidth(NAV_MIN_WIDTH)
        self.nav.setMaximumWidth(NAV_MAX_WIDTH)
        self.nav.setWordWrap(False)                 # 折行会让行高参差，靠加宽/悬浮提示更清楚
        self.nav.setTextElideMode(Qt.ElideRight)    # 真的放不下才省「…」，完整文本在 tooltip
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav.setStyleSheet("QListWidget{font-size:12px;}")
        self.nav.currentRowChanged.connect(self.on_nav_changed)
        splitter.addWidget(self.nav)
        self.stack = QStackedWidget()
        splitter.addWidget(self.stack)
        splitter.setStretchFactor(0, 0)             # 拖导航不动内容页的比例
        splitter.setStretchFactor(1, 1)
        splitter.splitterMoved.connect(self.on_nav_splitter_moved)
        self.nav_splitter = splitter
        root.addWidget(splitter, 1)

        self.fill(pages, meta)
        self.refresh_credentials()
        self._watcher = DataWatcher(self, target=self.current_target, db_path=self.db_path,
                                    interval_ms=watch_interval_ms)
        self._watcher.changed.connect(self.on_data_changed)
        if self.auto_refresh:
            self._watcher.start()
        self.update_watch_label()

        # 本地计时：秒级推算到期 → 到点就地重画；真有到点的才考虑按节流去采集
        self._scheduler = TickScheduler(self, store_getter=self.tick_store,
                                        enabled=self.tick_sync, interval_ms=tick_interval_ms,
                                        policy=self.pace_policy)
        self._scheduler.ticked.connect(self.on_tick)
        self._scheduler.due_changed.connect(self.on_due_changed)
        # ⚠ `fetch_requested` **不再连接**：定时采集已停用（见 TickScheduler 文档）。
        # 采集只由事件触发：`refresh_now()`（操作失败 / 服务端与本机不一致）。
        if self.tick_sync:
            self._scheduler.start()
        else:
            self._scheduler.poll()

        # 秒级倒计时：**只重算当前页、只读内存里的报文**（不读库、不发包）。
        # 心跳是 5 秒一次、还要算排程，拿它做秒表太重；这里单独一个 1 秒的轻定时器。
        self._countdown_timer = QTimer(self)
        self._countdown_timer.setInterval(COUNTDOWN_REFRESH_MS)
        self._countdown_timer.timeout.connect(self.maybe_refresh_countdown)
        self._countdown_timer.start()

        # ⚠ 通道调度必须有自己的时钟：`TickScheduler` 的定时器只在「本地计时」开关打开时
        # 才 `start()`（默认是关的，用户 prefs 里 tick_sync=false）。以前把 `dispatch_lanes()`
        # 挂在 `on_tick` 上，结果「本地计时关着 → 六条通道一条都不跑」——
        # 表现就是「自动化开关全开着，什么都不动」（2026-10-18 实测：只有页面刷新时才顺带跑一拍）。
        self._lane_timer = QTimer(self)
        self._lane_timer.setInterval(LANE_TICK_MS)
        self._lane_timer.timeout.connect(self.dispatch_lanes)
        self._lane_timer.start()

        # ---- 数据目录滚动回收：每小时一次（2026-11-05）----
        # 以前只在启动时清一次，程序连跑几天过期文件就一直堆着（一天 ~1.7 万条请求
        # × 2 个报文文件，几个不重启就是几十万个小文件）。现在每个整点把**每个账号**
        # 都按策略清一遍；没有要删的就完全静默，不占状态行。
        self._retention_timer = QTimer(self)
        self._retention_timer.setInterval(60 * 60 * 1000)
        self._retention_timer.timeout.connect(self.run_retention_sweep)
        self._retention_timer.start()

        if self.auto_sync:
            QTimer.singleShot(AUTO_SYNC_DELAY_MS, self.auto_sync_once)

    # ---- 界面开关：改了就生效、并且**记住**（data/accounts/<id>/ui_prefs.json）----
    def _save_prefs(self, **patch) -> None:
        """把开关状态写进偏好文件；`persist_prefs=False`（自检）时只记内存。"""
        if not self._persist_prefs:
            return
        try:
            self._prefs = ui_prefs.save(patch, self._prefs_path)
        except Exception:  # noqa: BLE001 —— 记不住一个开关，不该中断正在跑的自动化
            pass

    def _apply_toggle(self, key: str, checked: bool) -> None:
        """页面开关的回调分发（`{"toggle": key, "checked": bool}` → 对应 toggled 处理）。"""
        handlers = {
            "auto_harvest": self.on_auto_harvest_toggled,
            "auto_orders": self.on_auto_orders_toggled,
            "auto_feed": self.on_auto_feed_toggled,
            "auto_factory": self.on_auto_factory_toggled,
            "auto_restock": self.on_auto_restock_toggled,
            "auto_sell": self.on_auto_sell_toggled,
            "auto_checkin": self.on_auto_checkin_toggled,
            "auto_market": self.on_auto_market_toggled,
            "auto_npc": self.on_auto_npc_toggled,
            "auto_train": self.on_auto_train_toggled,
            "auto_panda": self.on_auto_panda_toggled,
            "auto_secret_shop": self.on_auto_secret_shop_toggled,
            "auto_giftbox": self.on_auto_giftbox_toggled,
            "auto_ad": self.on_auto_ad_toggled,
            "auto_nest": self.on_auto_nest_toggled,
            "auto_hive": self.on_auto_hive_toggled,
            "auto_fishery": self.on_auto_fishery_toggled,
            "tick_sync": self.on_tick_toggled,
            "auto_refresh": self.on_auto_refresh_toggled,
            "confirm_actions": self.on_confirm_toggled,
        }
        handler = handlers.get(str(key))
        if handler is None:
            return
        handler(bool(checked))
        self.refresh_switch_blocks()

    def _auto_switch_block(self, page_id: str) -> dict | None:
        """开关块（自动化开关跟着板块走）。

        2026-11-12 用户要求「重构界面，更简洁美观」：不再往块尾追加
        「**判定条件（每 2 秒…）**：…」那一长串解释行 —— 触发口径的完整说明
        仍在每个开关的 tooltip（悬停可见）与 `lover_lanes.LANES[].trigger` 里。
        """
        return self._auto_switch_block_base(page_id)

    def _auto_switch_block_base(self, page_id: str) -> dict | None:
        """某一页该挂哪些自动化开关 —— **功能跟着板块走**。

        * 农田页：自动收获（成熟即收）；
        * 工厂页：自动收完工（成品完工就入仓，纯收益）；
        * 订单页：自动跑订单（删单 + 补货 + 逐单提交）；
        * 养殖页：自动喂养（缺饲料就在饲料厂排产，一锅 3 份）。

        别的页返回 None。文案（含频率纪律）都写进 tooltip，开关旁边就能看到代价。
        """
        if page_id == "fields":
            return switches("自动化 · 农田", [
                {"key": "auto_harvest", "label": "自动收获（农田成熟即收）",
                 "checked": self.auto_harvest,
                 "tip": "开（默认）：种植成功（服务端 result==1 且回写）后，按「报文时刻 + left_time」"
                        "在本地排程；到点那一刻自动走**与手点按钮完全相同**的收获链路"
                        "（预演 → 逐条新 ts/签名 → 受理才回写）。\n"
                        "**触发条件是「有地块熟了」，不是「数据变了」**：每 2 秒读一次本地库"
                        "（0 发包、毫秒级），哪块地的成熟时刻到了就**立刻收**，"
                        "不等新采集、不等轮次。只有**真发了收获请求**的那一轮之后才隔 20 秒"
                        "（服务端礼貌）；条件满足后的最小防抖 8 秒。"
                        "**成熟的多少收多少 —— 不设块数上限、也不设每日轮次上限**"
                        "（2026-10-20 改；想限量才自己给 max_fields_per_round / "
                        "max_rounds_per_day 一个正数），失败退避 120s×2^n（上限 10 分钟）。\n"
                        "快照过期（超过 5 分钟）**不再整轮停摆**：本地按 plant_time + 生长时长"
                        "算得到期的照样收（收获请求只要地块 id，不需要快照），同时按节流试着"
                        "对齐一次；只有本地也算不出到期，才等新数据。\n"
                        "关掉：只在界面上显示成熟状态，绝不自作主张发包。"},
            ])
        if page_id == "factories":
            return switches("自动化 · 工厂", [
                {"key": "auto_factory", "label": "自动收完工（工厂成品完工即收）",
                 "checked": self.auto_factory,
                 "tip": "开（默认）：每 2 秒读一次本地库判「有锅完工了吗」（0 发包、毫秒级），"
                        "**一完工就收**——不等数据变化、不等轮次。"
                        "走**与手点「收全部完工产品」完全相同**的链路"
                        "（预演 → 每座厂一条新 ts/签名 → 受理才回写）。\n"
                        "收成品是**纯收益**：不花原料、不给经验以外的任何东西，"
                        "所以默认开着；成品躺在队列里不占槽位也不会自己进仓库。\n"
                        "「下一锅什么时候完工」是本地算的：每 2 秒判一次，"
                        "**一完工就收**（不等数据变化、不等到点轮次）；"
                        "只有**真发了请求**的那一轮之后才隔 "
                        f"{AUTO_FACTORY_INTERVAL_MS // 1000} 秒（±"
                        f"{int(AUTO_FACTORY_INTERVAL_SPREAD * 100)}% 抖动），"
                        f"每天最多 {AUTO_FACTORY_MAX_PER_DAY} 个发包轮；\n"
                        "货仓放不下时**一条都不发**（服务端会整批回 20007），"
                        "状态行会写「现有 N/上限」并软退避 60 秒，"
                        "清完库存下一轮自动继续。\n"
                        "关掉：只在界面上显示「可收」，绝不自作主张发包。"},
            ])
        if page_id == "orders":
            return switches("自动化 · 订单", [
                {"key": "auto_orders", "label": "自动跑订单（删单+补货+逐单提交）",
                 "checked": self.auto_orders,
                 "tip": "开着的时候，每 2 秒读一次订单板判「有能提交 / 待领奖 / 该删的单吗」"
                        "（0 发包、毫秒级），**一有就立刻跑一轮**，走和手点按钮同一条路径：\n"
                        "取单 → 领奖 → 按规则删单 → 缺货自动生产 → **一轮最多交 3 单**"
                        f"（每单隔 {order_mod.DEFAULT_DELAY:g} 秒）→ "
                        "等 10 秒 → 再取一次 → 领奖。\n"
                        "⚠ 提交会**真的扣掉仓库里的货**，所以默认关闭；"
                        "判定是本地做的（每 2 秒一次，有能交的单就立刻跑），"
                        f"两轮之间至少隔 {self.auto_order_interval_ms // 1000} 秒"
                        f"（±{int(AUTO_ORDER_INTERVAL_SPREAD * 100)}% 抖动）、"
                        "不设每日发包上限（一直跑）；"
                        "货不够 / 在倒计时的单不会提交。"},
            ])
        if page_id == "barn":
            return switches("自动化 · 库存监控（能生产就生产 / 高于上限才卖）", [
                {"key": "auto_restock", "label": "自动补货（能生产就生产，不看逐物品设置）",
                 "checked": self.auto_restock,
                 "tip": "开着的时候，每 2 秒读一次本地库，判「还有待补货、并且工厂有空位或地块空着吗」"
                        "—— 与页面上「能生产就生产」显示的是**同一份计划**，"
                        "**一满足就立刻排**（不等数据变化、不等轮次）。这一步不发包：\n"
                        "· 不看逐物品「自动生产」开关，但**看上下限**：\n"
                        "   · 设了**上限** → 补到上限（与自动出售同一个上界，不会补了又卖）；\n"
                        "   · 只设了**下限**（上限留空）→ **补到下限就停**，不会因为没填上限就被顶到软顶；\n"
                        "   · **上下限都没填** → **不自动补**（以前会按软顶 20 硬补一堆，纯属白烧原料）；\n"
                        f"   · 软顶 {int(getattr(sp, 'DEFAULT_FILL_CAP', 20))} 只当**天花板**（上限填得比它高时仍按它封顶）；\n"
                        "· 按**生产耗时最短**优先排（库存回补最快），同耗时先补更缺的；\n"
                        "· 原料不够时按生长时间升序补种对应作物（有空地、金币够才种）；\n"
                        "· ⚠ **只管工厂 + 种植**：鸡蛋/牛奶/猪肉/羊毛这类养殖产物不在这里补 —— "
                        "动物到点由「养殖自动喂养」通道收货，收了才进仓库（见养殖页）。\n"
                        "· ⚠ **饲料厂（105001）也不在这里**：它已搬到养殖页，饲料缺多少由"
                        "「自动喂养」按空闲动物数算（一锅 3 份），补货不再排它、避免两边各排一锅。\n"
                        "⚠ 会真的花原料与金币；关掉：只在仓库页手动点「能生产就生产」。"},
                {"key": "auto_sell", "label": "自动出售（逐物品「自动出售」打开的那些）",
                 "checked": self.auto_sell,
                 "tip": "开着的时候，每 2 秒读一次本地库，判「有没有**高于上限、且那一行开了"
                        "「自动出售」**的物品」——这一步不发包；"
                        "**一超上限就立刻卖**（不等数据变化）；卖完那一轮之后隔 "
                        f"{lanes_mod.LANE_BY_KEY['sell'].interval_ms // 1000} 秒再卖下一批）。\n"
                        "只卖到上限为止，不会把库存清空；一次一种物品一条请求。\n"
                        "⚠ 卖东西不可逆；没打开逐物品「自动出售」的物品不会被动。\n"
                        "关掉：只在仓库页手动点「按策略出售超上限」。"},
            ])
        if page_id == "fishery":
            return switches("自动化 · 鱼饵垂钓", [
                {"key": "auto_fishery", "label": "自动垂钓",
                 "checked": self.auto_fishery,
                 "tip": "开着的时候，每 2 秒读一次本地库判「现在能不能钓 / 诱饵缺不缺」——"
                        "这一步**不发包**；条件一满足就立刻跑一轮。\n"
                        "一轮固定顺序（顺序不能换）：\n"
                        "① 收渔场里已完工的产物（渔场**只有 1 个槽位**，不收就排不进下一条）；\n"
                        "② 垂钓（`fishery/fish`，一次耗 1 份诱饵）；\n"
                        "③ 等 10 秒（配置表产物时长）+ 2 秒余量，再收；\n"
                        "④ 诱饵低于下限 → 在鱼饵厂排产（一锅 1 份，受槽位与原料限制）。\n"
                        "判据全读服务端：`left_time=-1` 才能钓、`fish_count` 记本周期已钓几次"
                        "（上限 2），下一周期 = `op_time + left_time`（本地可算，不轮询）。\n"
                        f"另有一道闸：快照超过 {frh.limit_of('farm.fishery') // 60000} 分钟"
                        "就不拿它决定钓不钓（先去刷新一次，别拿旧周期瞎发）。"},
            ])
        if page_id == "orchard":
            return switches("自动化 · 蜂箱", [
                {"key": "auto_hive", "label": "自动收蜂糖（满 100 才收）",
                 "checked": self.auto_hive,
                 "tip": "开着的时候，每 2 秒读一次本地库判「有没有蜂箱攒满 100 蜜」——"
                        "这一步**不发包**；一满箱就自动收（与手点按钮完全同一条链路）。\n"
                        "判据（用户 2026-10-29 确认）：**箱内蜜满 100 才能收**。"
                        "实测过 50 蜜时 `beehive/harvest` 回 `20046 蜂蜜还不能收获`。\n"
                        "**为什么强调「先刷新」**：第一次被拒就是拿过期快照（本地显示 100、"
                        "真实值 50）去收的。所以这里有两道闸 ——\n"
                        f"· 快照超过 {fter.HIVE_STALE_MS // 60000} 分钟就不拿它决定收不收"
                        "（先去刷新）；\n"
                        "· 被 20046 拒过且蜜量没变，"
                        f"{fter.HIVE_REFUSE_BACKOFF_MS // 60000} 分钟内不再试；"
                        "蜜量一变立刻重新允许。\n"
                        "⚠ 不收的代价是双向的：箱满 → 蜜蜂停工 → 花丛的花蜜也不再降。"},
            ])
        if page_id == "yards":
            return switches("自动化 · 养殖", [
                {"key": "auto_feed", "label": "自动喂养（空闲就喂，缺料才产 · 一锅 3 份）",
                 "checked": self.auto_feed,
                 "tip": "开着的时候，每 2 秒读一次本地库判「有动物空闲 / 有产物待收 / 饲料够不够」"
                        "（0 发包、毫秒级），**一满足就立刻执行**，和手点「自动喂养一轮」"
                        "完全同一条路径：\n"
                        "① **检测到空闲 → 直接喂**（一份饲料喂一只）；\n"
                        "② 饲料不够 → 才给**对应**饲料排产，**一次一锅 3 份**"
                        "（鸡饲料 2 小麦+1 玉米/300 秒，牛饲料 1 玉米+2 胡萝卜/600 秒）；"
                        "缺 7 份排 3 锅、缺 1 份也排 1 锅，不拆半锅；\n"
                        "②-1 **有第二座饲料厂就一起用**（2026-10-25）：缺口按各厂空位分摊，"
                        "两座厂并行开工，不会第一座塞满、第二座干看着；两座厂抢的是同一个谷仓，"
                        "原料按跨厂累计扣减，不会两边各扣一遍；\n"
                        "③ 饲料厂里有做好的 → 先收进仓库再喂（在产的不算「现有」）；\n"
                        "④ **收动物产物只收到仓库里设的上限**（逐物品策略的 `max_count`，0 = 不限）："
                        "现有 18、上限 20、可收 5 只 → 只收 2 只，其余留在栏里，不灌爆仓库。\n"
                        "⚠ 缺口 = 需求 − 现有 − 待收 − **在产**：厂里已经排着的锅算进去，"
                        "所以不会每轮重复排产；在产到货前那几只就等着，不硬喂。\n"
                        "饲料厂已搬到本页（原来是工厂页）：收成品 / 排产 / 取消在产都在下方操作区。\n"
                        "排产受饲料厂空位（默认 2 个）、谷仓原料、解锁等级三重限制，"
                        "排不满会在状态行写清原因；完工后下一轮自动收进来接着喂。\n"
                        "只有**真发了请求**的那一轮之后才隔 "
                        f"{AUTO_FEED_INTERVAL_MS // 1000} 秒，"
                        f"每天最多 {AUTO_FEED_MAX_PER_DAY} 个发包轮。\n"
                        "⚠ 会真的花饲料和原料（小麦/玉米/胡萝卜），所以默认关闭。"},
            ])
        if page_id == "checkin":
            return switches("自动化 · 每日想你（打卡）", [
                {"key": "auto_checkin", "label": "每天自动想你（打卡）",
                 "checked": self.auto_checkin,
                 "tip": "开（默认）：每天第一次判定时发一条 `daily/miss`，**打完就停**。\n"
                        "要不要打是本地判断（读本号 checkin_state.json 里「今天有没有想过」）："
                        "**当天打过就直接不再判定**——不是「起一轮再跳过」，而是连预演都不做，"
                        "「现在」列会显示 `✔ 今天已经想过`。所以一天只会真发一次；"
                        "重复打服务端会回 2205，也按「打过了」处理。\n"
                        "通道独立于农场：不等 panorama 同步、不占农场的发包节奏，"
                        "游戏没开也能打（它走的是 mp.welove520.com，与农场是两个域名）。\n"
                        "打完顺手读本月/上月打卡记录与纪念日，页面立刻就地更新（月历/连签）。\n"
                        "关掉：只在「每日想你」页手动点「今天想你」。",
                 },
                {"key": "auto_giftbox", "label": "农场宝箱：场上有免费的就开",
                 "checked": self.auto_giftbox,
                 "tip": "开（默认）：**只开免费的箱子**，要花彩虹币的一律不碰。\n"
                        "判据是全景 `msg_type=2.gift_box` 的 `cost_rainbow_coin`：\n"
                        "· 为 0 → `giftbox/open`（带 `rainbow_coin=0`），开完再看下一个；\n"
                        "· 大于 0 → **立刻停**，连尝试请求都不发（绝不花彩虹币）；\n"
                        "· 没有 `gift_box` → 场上没箱子，一条请求都不发。\n"
                        "判据每次「⟳ 获取最新数据」/ 事件采集都会同步进本地，"
                        "所以探针 0 发包就知道场上有没有免费箱，一出现就开。\n"
                        "一轮最多开 6 个（防服务端异常时无限循环），开完探针自己转 idle；"
                        "每天最多 24 轮只是兜底。\n"
                        "关掉：只在宝箱卡片上手动点「开免费宝箱」。",
                 },
                {"key": "auto_ad", "label": "广告奖励：有次数就领（随机奖励 / 体力）",
                 "checked": self.auto_ad,
                 "tip": "**默认关**——请先看完再说要不要开。\n"
                        "开：有次数就自动领 `ad-video/view`（随机奖励：彩虹币 / 仓库物品）与 "
                        "`ad-video/obtain/accEnergy`（体力 +60）。\n"
                        "次数读全景 `msg_type=172.ad_leftcounts`：那一类是 0 就**一条请求都不发**；"
                        "领到服务端回 20150 立即停（以服务端为准，不信本地计数）。\n"
                        "⚠ 实测服务端**不校验 `play_id`**：随手编的 6 位数一样发奖。"
                        "所以这条通道本质是「跳过广告直接领」—— 次数与奖励仍在服务端留痕，"
                        "不是零风险。这就是它默认关闭、要你自己点开的原因。\n"
                        "每天最多 12 轮兜底；关掉：只在广告卡片上手动点「领广告奖励」。",
                 },
            ])
        if page_id == "nest":
            return switches("自动化 · 鸟巢", [
                {"key": "auto_nest", "label": "鸟巢每 30 分钟自动刷新（有存量就收）",
                 "checked": self.auto_nest,
                 "tip": "开（默认）：**每 30 分钟**拉一次只读 `gardennest/nestlist`，"
                        "把 `currCount > 0` 的巢逐个 `collect`（有几件收几件，不等满）。\n"
                        "为什么是时间驱动：鸟巢的存量只存在于服务端，本地那份只是上一轮的快照，"
                        "判不出「现在有几件」；而这条通道每跑一轮都要写一次 "
                        "`checkin_state.json`，若按「数据变了就重算」它就会每 2 秒自己触发自己。\n"
                        "收鸟巢**不花任何货币**（`collect` 的 body 只有 `item_id`，"
                        "不像宝箱有 `cost_rainbow_coin`），所以默认开着。\n"
                        "空巢（status=2）与飞行中还没产出的巢**一个请求都不发**；"
                        "每天最多 50 轮。\n"
                        "关掉：只在「鸟巢」页手动点「收鸟巢 / 查鸟巢」。",
                 }])
        if page_id == "market":
            return switches("自动化 · 市场", [
                {"key": "auto_market", "label": "市场到刷新点自动买名单里的物品",
                 "checked": self.auto_market,
                 "tip": "开（默认）：市场刷新点（服务端 `next_refresh_time`，实测 23:00 整）"
                        "到了之后，拉一次只读 `market/query`，再拉一次全景读金币余额，"
                        "然后按本号 `market_watch.json` 的名单买。\n"
                        "**名单是显式授权**：名单空的号，一格都不会买；名单顺序 = 优先级。\n"
                        "三道闸：① 只买 `soldOut=0` 且在名单里的格子；"
                        "② 买完金币余额低于「金币下限」的格子直接跳过（预算按「余额 − 已花」逐格扣）；"
                        "③ 读不到金币余额就一格都不买 —— 不拿过期余额花钱。\n"
                        "节奏不是固定间隔：跟着服务端给的刷新点走，一次刷新只买一轮"
                        "（买完服务端会回同一个 `next_refresh_time`，不会自己触发自己）。\n"
                        "关掉：只在「市场」页手动点「查市场」。",
                 }])
        if page_id == "npc":
            return switches("自动化 · 小动物找物品", [
                {"key": "auto_npc", "label": "小动物订单按名单完成 / 取消（每 10 分钟）",
                 "checked": self.auto_npc,
                 "tip": "开（默认）：**每 10 分钟**拉一次只读全景，读 `msg_type=16` 的订单池"
                        "（就在 `messages[2]`，不额外发查询）与 `msg_type=3` 的仓库库存。\n"
                        "**名单是显式授权**：`npc_order_watch.json` 名单空的号，一单都不动。\n"
                        "① 名单里的单 + 仓库够 → `npc/order/complete`（`rainbow_coin` 恒为 0，"
                        "缺货在本地拦下，**绝不花彩虹币补齐**）；\n"
                        "② 名单里的单但仓库不够 → 留着等收获，不取消；\n"
                        "③ 不在名单的单 → `npc/order/refuse` 腾槽。\n"
                        "⚠ 只动**已到场**的单：`appear_left_time > 0` 表示小动物还在路上，"
                        "这时 complete / refuse 都会回 `20095`（实测两单都这样）；"
                        "客户端 `NPCManager.tick()` 也是到点才 `initNPC` 把小动物放到场上。\n"
                        "完成 / 取消后服务端立刻补一单到同槽位，一轮只处理开局快照。\n"
                        "关掉：只在「小动物」页手动点「查订单」。",
                 }])
        if page_id == "train":
            return switches("自动化 · 火车", [
                {"key": "auto_train", "label": "火车每 10 分钟自动领奖 / 装箱 / 缺货排产",
                 "checked": self.auto_train,
                 "tip": "开（默认）：**每 10 分钟**拉一次只读全景，读 `msg_type=127` 火车"
                        "（就在 `messages[23]`）与 `msg_type=3` 库存。\n"
                        "① `box_status=2`（可领奖）的车厢 → 每列一条 `train/collect`，"
                        "`slots=700201:2,700201:3` 多节一次传（38053~38055 是手点三次）；\n"
                        "② `train_status=0`（未装满）+ `box_status=0`（未装箱）+ 库存够 "
                        "→ `train/containerize` 逐节装箱（`rainbow_coin` 恒为 0，"
                        "缺货在本地拦下，**绝不花彩虹币补齐**）；\n"
                        "③ 车厢缺什么就排产 —— **这一轮的上限临时取车厢需求量**："
                        "单节要 6 件、物品上限只填了 2 也照样排到 6，"
                        "否则永远凑不满那一节（日常补货仍按你设的上限，不受影响）；\n"
                        "④ 领过奖的列车本轮**不再装箱**：服务端已给整列换了一单新需求"
                        "（38055 抓包），拿旧快照装会发错。\n"
                        "⚠ 与市场/小动物相反：`train_watch.json` **空名单 = 不限种类**"
                        "（车厢要什么装什么）；担心稀有货被装走就把名单填上。\n"
                        "关掉：只在「火车」页手动点「跑一轮火车」。",
                 }])
        if page_id == "panda":
            return switches("自动化 · 熊猫侦探社", [
                {"key": "auto_panda",
                 "label": "熊猫侦探社：到点就找物 + 买数量最多那档",
                 "checked": self.auto_panda,
                 "tip": "开（默认）：每拍看一眼本地那份 `msg_type=29`，**判得出什么时候该动就动**，"
                        "不是死等固定间隔：\n"
                        "① 睡觉中（`sleep_left_time>0`）→ 一动不动，等到服务端给的醒来的那一刻。"
                        "「两小时间隔」不是 find 的冷却，**是买完之后要睡**"
                        "（`panda/buy` 回执 `sleep_left_time=7200000`；买完 2 分钟再 find 就是 "
                        "`20047 小熊猫正在睡觉`）；\n"
                        "② 有结果（`findItemLeftTime > now`）→ 立刻 `panda/buy` 买**数量最多**那档"
                        "（`only_id` = 那一档的 `id`，不是 `item_id`）。结果只有 3 小时，"
                        "不买就白找了；\n"
                        "③ 醒着又没结果 → 按名单目标 `panda/find`（**免费**），拿到报价接着买。\n"
                        "⚠ 空名单 = **什么都不找**（与火车的「空 = 不限」相反）：找物免费但买下要花金币，"
                        "所以必须显式选一件。\n"
                        "⚠ `max_coin`（单档限价）> 0 时只买总价不超过它的档；金币余额不够的档直接跳过 —— "
                        "挡完一个不剩就**一条都不发**。\n"
                        "⚠ **绝不自动雇佣**：`panda/hire` 花彩虹币（15/60/100），只有页面上那一个手动按钮。\n"
                        "一天最多 12 轮（每一轮 1 条全景 + 最多 2 条写请求）。\n"
                        "关掉：只在「熊猫侦探社」页手动点「买数量最多那档」。",
                 }])
        if page_id == "secretshop":
            return switches("自动化 · 神秘商店", [
                {"key": "auto_secret_shop",
                 "label": "神秘商店：刷新后按名单 + 保底自动兑换",
                 "checked": self.auto_secret_shop,
                 "tip": "开（默认）：**每天 20:00 刷新**之后跑一轮 —— 拉一次只读 `secretshop`"
                        "（`coupon_shop` 彩券商店 + `crystal_shop` 水晶商店），读本地库存，"
                        "按 `secretshop_watch.json` 判定，再逐条 `secretshop/buy`。\n"
                        "判定顺序：\n"
                        "① `buy_count_left=0`（已兑完）→ 跳过，一个请求都不发；\n"
                        "② 扭蛋券 200005（两个商店都有、不限次）→ **独立判定**：看它自己的开关 + "
                        "彩券/水晶保底（换完每种颜色低于保底就不换），会重复换到买不动或到单轮上限；\n"
                        "③ 其它商品 → 在名单里才换（名单顺序无关，够钱就换）；\n"
                        "④ 货币按「本轮已花」逐笔扣，扣不动就停。\n"
                        "⚠ `rainbow_coin` 恒 0 —— 绝不用彩虹币补差价；真失败就停，不硬打后面的。\n"
                        "刷新点：响应里带 `next_refresh_time` 就听服务端的，没带按每天 20:00 算。\n"
                        "关掉：只在「神秘商店」页手动点「自动兑换一轮」或逐件「兑换」。",
                 }])

        return None

    def inject_auto_switches(self, pages: list[dict]) -> list[dict]:
        """把「自动化」开关块插到对应页的**最前面**（幂等：先清掉旧的开关块）。"""
        for item in pages or []:
            page_id = str(item.get("id") or "")
            block = self._auto_switch_block(page_id)
            blocks = [b for b in (item.get("blocks") or []) if b.get("kind") != "switches"]
            if block is not None:
                blocks.insert(0, block)
            # 2026-10-31 用户口径：谷仓页不再挂「自动化通道状态」表（每条通道一条线程的
            # 明细留在自动化页看）。旧实现每次刷新都往页面尾追加一张 6 列表，
            # 现在整段删掉；顺手清掉历史上已插入的旧块，避免热更新残留。
            blocks = [b for b in blocks
                      if not (b.get("kind") == "table"
                              and str(b.get("title") or "").startswith("自动化通道状态"))]
            item["blocks"] = blocks
        return pages

    def refresh_switch_blocks(self) -> None:
        """开关改完后**就地**回填勾选状态（不读库、不发包、不动别的块）。"""
        for page_id, view in self._views.items():
            block = self._auto_switch_block(page_id)
            if block is None:
                continue
            item = dict(view.item)
            blocks = list(item.get("blocks") or [])
            for index, old in enumerate(blocks):
                if old.get("kind") == "switches":
                    blocks[index] = block
                    break
            else:
                blocks.insert(0, block)
            item["blocks"] = blocks
            item["id"] = page_id
            try:
                view.apply(item)
            except Exception:  # noqa: BLE001 —— 回填失败最多是勾选晚一拍，不能影响开关生效
                pass

    # ---- 本地计时 ----
    def tick_store(self):
        """定时器用的库连接：复用操作层那条（懒建一次，窗口关闭时统一关）。"""
        try:
            ctx = self.action_ctx()
        except Exception:  # noqa: BLE001 —— 库不可用：定时器只显示「没有数据库」
            return None
        return getattr(ctx, "store", None)

    def on_tick(self, info: dict) -> None:
        """每次心跳刷新状态栏文案（不发包），顺便看看农田有没有成熟该收的。"""
        self._tick_info = dict(info or {})
        self.update_tick_label()
        self.maybe_refresh_countdown()
        # 自动化：**每条通道各起一条线程**（农田/工厂/养殖/订单/补货/出售），
        # 谁到点谁跑，互不等待 —— 收工厂的那几秒不再挡住农田收获。
        self.dispatch_lanes()

    # ---- 自动化总开关：一键停/启全部通道（2026-10-25）----
    def on_master_toggled(self) -> None:
        self.set_auto_master(not self.auto_master)

    def set_auto_master(self, on: bool, *, announce: bool = True) -> None:
        """切总开关：落盘（按账号记住）→ 换按钮样式 → 状态行说明。

        停止**不掐正在跑的线程**：通道线程里的写请求发到一半掐掉，比发两遍更糟；
        表现是「这一轮跑完，下一拍起不再有新轮次」（心跳里 `lane_enabled` 一律 False）。
        """
        self.auto_master = bool(on)
        self._save_prefs(auto_master=self.auto_master)
        self._style_master_button()
        self._log_lane("all", "master",
                       "总开关：启动全部自动化通道" if on
                       else "总开关：停止全部自动化通道（已在跑的这轮跑完，不再起新一轮）")
        if announce:
            self.lbl_message.setStyleSheet("color:#27500A;" if on else "color:#8a2b0b;")
            self.lbl_message.setText(
                "▶ 自动化已全部启动：各通道按各页分开关与条件照常跑"
                if on else
                "⏸ 自动化已全部停止：不再起新一轮（正在跑的这轮会跑完）；"
                "各页分开关保持原样，再点一次同一按钮即可恢复")
        self.update_tick_label()

    def _style_master_button(self) -> None:
        """运行中 = 绿色「⏸ 停止自动化」；已停 = 红色「▶ 启动自动化」（一眼可辨）。"""
        if self.auto_master:
            self.btn_master.setText("⏸ 停止自动化")
            self.btn_master.setStyleSheet(
                "QPushButton{background:#e8f3e2;color:#27500A;font-weight:bold;"
                "padding:4px 12px;border:1px solid #9dbf8d;border-radius:4px;}"
                "QPushButton:hover{background:#dcedd2;}")
        else:
            self.btn_master.setText("▶ 启动自动化")
            self.btn_master.setStyleSheet(
                "QPushButton{background:#fdeeee;color:#a12626;font-weight:bold;"
                "padding:4px 12px;border:1px solid #d9a0a0;border-radius:4px;}"
                "QPushButton:hover{background:#f9dfdf;}")

    # ---- 自动收获：种植成功后排程 → 到点自动收（与手点按钮同一条路径）----
    def on_auto_harvest_toggled(self, checked: bool) -> None:
        self.auto_harvest = bool(checked)
        store = self.tick_store()
        if store is not None:
            try:
                auto_mod.set_enabled(store, self.auto_harvest)   # 落库：CLI 与看板共享同一开关
            except Exception:  # noqa: BLE001
                pass
        self._save_prefs(auto_harvest=self.auto_harvest)          # 落盘：下次启动保持
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动收获：作物成熟那一刻自动收（成熟时刻本地算；只发包后才隔 20 秒、"
            "成熟多少收多少、失败退避）。"
            if checked else "已关闭自动收获：只显示成熟状态，不再自动发包。")
        self.update_tick_label()

    def _build_harvest(self, ctx) -> tuple[object, str, dict]:
        """农田这一轮该收什么 → `(preview, 说明, info)`。只读、不发包。

        **主线程（画按钮/自检）和通道线程（自动跑）走同一个函数** —— 自动跑不是另一套逻辑，
        只是「谁来触发」不同。
        """
        decision = auto_mod.gate(ctx.store, policy=self.auto_policy)
        if not decision.allowed:
            return None, decision.message, {"gate": decision, "next_due_ms":
                                           (decision.state or {}).get("next_due_ms") or 0}
        preview = auto_mod.build_preview(ctx)
        info = {"gate": decision, "next_due_ms":
                (decision.state or {}).get("next_due_ms") or 0}
        if not preview.sendable:
            return None, "；".join(preview.problems) or "没有可发的请求", info
        return preview, decision.message, info

    def auto_harvest_preview(self):
        """算「这一轮该收什么」→ `(preview 或 None, 人话说明)`。**不发包**（自检就测这个）。"""
        if not self.auto_harvest:
            return None, "自动收获已关闭"
        if self._acting or self._fetching:
            return None, "正在执行其它操作，本轮跳过"
        ok, why = self.lanes.due("harvest")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None:
            return None, "没有可用数据库"
        try:
            preview, why, info = self._build_harvest(ctx)
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001
            return None, f"预演失败：{type(error).__name__}: {error}"
        self._last_harvest_gate = info.get("gate")   # 给「快照旧/仓库满要不要先探一次」用
        return preview, why

    # ---- 任务通道：一件事一条线程（2026-10-17 起，不再「一个心跳串行 if」）----
    def lane_enabled(self, key: str) -> bool:
        """这条通道的总开关（每个开关仍然挂在它自己的板块页上）。

        顶部「停止/启动自动化」按钮是**总闸**：停了以后所有通道一律 False ——
        分开关只是保持原样，恢复总闸后原样生效（不用重新勾）。
        """
        if not getattr(self, "auto_master", True):
            return False
        return {
            "harvest": self.auto_harvest,
            "factory": self.auto_factory,
            "hive": self.auto_hive,
            "fishery": self.auto_fishery,
            "feed": self.auto_feed,
            "orders": self.auto_orders,
            "restock": self.auto_restock,
            "sell": self.auto_sell,
            "checkin": self.auto_checkin,
            "nest": self.auto_nest,
            "market": self.auto_market,
            "npc": self.auto_npc,
            "train": self.auto_train,
            "panda": self.auto_panda,
            "secretshop": self.auto_secret_shop,
            "giftbox": self.auto_giftbox,
            "ad": self.auto_ad,
        }.get(str(key), False)

    def automation_meta(self, meta: dict) -> dict:
        """把「12 条通道运行态」与「每页待办」并进 meta（建页时只读它）。

        2026-10-26 P1：为什么注入而不是让页面直接问窗口 —— `page_*` 是模块级纯函数
        （`--dump`/自检也能跑），不该持有窗口引用；窗口只在建页**之前**把这一份快照
        塞进 meta，页面侧零改动就能用。

        「待办」的内容全部来自 `probe_lane()`：每 2 秒本地算一次、0 发包，
        所以这里只是把 `lane_log` 里那句话摆到页首，**不是新判据**。
        """
        rows: list[dict] = []
        todo: dict[str, list[str]] = {}
        for lane in lanes_mod.LANES:
            state = self.lanes.state(lane.key)
            enabled = self.lane_enabled(lane.key)
            last_text = ""
            if state.last_ms:
                last_text = time.strftime("%H:%M", time.localtime(state.last_ms / 1000))
            rows.append({
                "key": lane.key, "label": lane.label, "page": lane.page,
                "enabled": enabled, "busy": bool(state.busy),
                "fails": int(state.fails), "sends": int(state.sends_today),
                "cap": int(state.spec.max_per_day), "last": last_text,
                "why": state.probe_text or state.last_text or "",
                "trigger": lane.trigger,
            })
            if not enabled:
                continue
            try:
                probe = self.probe_lane(lane.key)
            except Exception:  # noqa: BLE001 —— 探针炸了不能挡住建页
                continue
            if probe is not None and probe.state == lanes_mod.PROBE_READY:
                todo.setdefault(lane.page, []).append(probe.why or lane.label)
        # 「写台账」与「数据偏差」两个面板（2026-10-29）：都读同一个库，0 发包。
        # 为什么放这一页：这页就是「现在的运行态 + 为什么不动」，而这两个面板回答的
        # 正是「上次那条写到底生效没」「我们依据的值是不是错的」——同一类问题。
        ledger = self._consistency_panels()
        return dict(meta or {}, _lanes=rows, _todo=todo,
                    _pending=ledger.get("pending") or {},
                    _drift=ledger.get("drift") or {},
                    _auto_master=bool(self.auto_master))

    def _consistency_panels(self) -> dict:
        """写台账 + 数据偏差（只读库，0 发包）。读不到就给空 —— 不能挡住建页。"""
        empty = {"pending": {}, "drift": {}}
        try:
            store = self.tick_store()
        except Exception:  # noqa: BLE001
            return empty
        if store is None:
            return empty
        out = dict(empty)
        try:
            import lover_pending
            out["pending"] = {"summary": lover_pending.summary(store),
                              "counts": lover_pending.counts(store),
                              "rows": lover_pending.panel_rows(store, limit=12)}
        except Exception:  # noqa: BLE001
            pass
        try:
            import lover_drift
            out["drift"] = {"summary": lover_drift.summary(store),
                            "counts": lover_drift.counts(store),
                            "rows": lover_drift.panel_rows(store, limit=12)}
        except Exception:  # noqa: BLE001
            pass
        return out

    def build_lane(self, key: str, ctx):
        """**通道线程里**执行的预演 → `(preview, 说明, info)`。只读、不发包、不碰 Qt。

        `info` 里会带闸门结论（农田那条通道用它判「要不要先探一次最新数据」）。
        """
        if key == "harvest":
            return self._build_harvest(ctx)
        if key == "feed":
            return self._build_feed(ctx)
        if key == "factory":
            return self._build_factory(ctx)
        if key == "hive":
            return self._build_hive(ctx)
        if key == "fishery":
            return self._build_fishery(ctx)
        if key == "orders":
            return self._build_orders(ctx)
        if key == "restock":
            return self._build_restock(ctx)
        if key == "sell":
            return self._build_sell(ctx)
        if key == "checkin":
            return self._build_checkin(ctx)
        if key == "nest":
            return self._build_nest(ctx)
        if key == "market":
            return self._build_market(ctx)
        if key == "npc":
            return self._build_npc(ctx)
        if key == "train":
            return self._build_train(ctx)
        if key == "panda":
            return self._build_panda(ctx)
        if key == "giftbox":
            return self._build_action(ctx, "farm.giftbox", "宝箱")
        if key == "ad":
            return self._build_action(ctx, "farm.ad", "广告奖励")
        if key == "secretshop":
            return self._build_action(ctx, "farm.secretshop", "神秘商店")
        return None, f"不认识的通道：{key}", {}

    def _build_action(self, ctx, action_id: str, what: str):
        """通用预演：**在通道线程里**跑 `build_preview`（只读、不发包、不碰 Qt）。

        ⚠ 2026-11-19 修：`secretshop` 通道以前**根本没有 build 分支** —— `build_lane()`
        一路落到末尾 `return None, "不认识的通道：secretshop", {}`，于是这条默认开着的
        通道自 2026-10-31 上线起一次都没真正跑过（594 账号 `lane_log.jsonl` 里
        「不认识的通道：secretshop」4158 条，全是 17ms 的跳过）。
        宝箱 / 广告也走这条路，别再各抄一份。

        预演说「不可发送」时（`preview.sendable` 为假）这一轮算**跳过**、0 发包 ——
        宝箱「上次看到的箱子要彩虹币」、广告「两类次数都是 0」都是这种情形。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": action_id, "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"{what}预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or f"可以跑一轮{what}")
        return preview, why, {}

    def _sync_settled(self) -> tuple[bool, str]:
        """启动后的第一轮同步结束了没 → `(可以动了吗, 等待原因)`。

        * 同步开关关着 → 直接放行（用户明确选择用本地库）；
        * 同步已结束（成功/失败/被节流都算「结束」）→ 放行；
        * 刚开始 1.5 秒 → 先等（`auto_sync_once` 有 1.2s 延迟）；
        * 最多等 120 秒：网络卡死时不能把整套自动化一起冻住，按快照龄自行判断。
        """
        if not self.chk_sync.isChecked():
            return True, ""
        if self._first_sync_ok:
            return True, ""
        waited = int(time.time() * 1000) - int(self._sync_started_ms or 0)
        if waited < 1500:
            return False, "启动同步马上开始：先等它（不拿旧快照发包）"
        if self._first_sync_at and not self._first_sync_ok:
            # 同步失败或被节流：只有「本地快照足够新」才敢动（刚采的不会重放已完成动作）
            age = self._snapshot_age_ms()
            if age is not None and age <= 120_000:
                return True, ""
            if waited < 120_000:
                minutes = "未知" if age is None else f"{age / 60000:.0f} 分钟前"
                return False, (f"启动同步没成功（本地快照 {minutes}）：先等一次成功同步，"
                               "或点「⟳ 获取最新数据」—— 拿旧快照发包只会 20002")
            return True, ""
        if waited < 120_000:
            return False, "启动同步还没结束：先等它（拿旧快照发包会 20002/20006）"
        return True, ""

    def _snapshot_age_ms(self) -> int | None:
        """当前库快照龄；读不到就 None（当作不知道，不拦）。"""
        ctx = self._action_ctx
        store = getattr(ctx, "store", None) if ctx is not None else None
        if store is None:
            return None
        try:
            return sp.snapshot_age_ms(store)
        except Exception:  # noqa: BLE001
            return None

    def _build_checkin(self, ctx):
        """打卡通道的预演：**在通道线程里**读本地状态 → 决定今天要不要发。

        它不读农场库（那是另一条链路），所以这里只看 `checkin_state.json`：
        今天已经打过 → 预演不可发 → 这一轮算「跳过」，一条包都不发。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "checkin.daily", "params": {}})
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"打卡预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以打今天的卡")
        return preview, why, {}

    def _build_nest(self, ctx):
        """鸟巢通道的预演：**在通道线程里**跑 `farm.nest` 的预演（只读、不发包）。

        与手点「收鸟巢」完全同一条链路：预演只列第一条只读 nestlist，
        真正要发几条 collect 取决于那一刻的 `currCount`，预演阶段不编造。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.nest", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"鸟巢预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以刷一次鸟巢")
        return preview, why, {}

    def _build_market(self, ctx):
        """市场通道的预演：**在通道线程里**跑 `farm.market` 的预演（只读、不发包）。

        预演只列第一条只读 market/query；买几格取决于那一刻的货架与余额，
        预演阶段不编造（与手点「查市场」完全同一条链路）。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.market", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"市场预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以查一次市场")
        return preview, why, {}

    def _build_npc(self, ctx):
        """小动物订单通道的预演：**在通道线程里**跑 `farm.npc` 的预演（只读、不发包）。

        预演只列第一条只读 panorama；完成 / 取消几单取决于那一刻的到场状态与库存，
        预演阶段不编造（与手点「查订单」完全同一条链路）。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.npc", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"小动物订单预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以查一次小动物订单")
        return preview, why, {}

    def _build_train(self, ctx):
        """火车通道的预演：**在通道线程里**跑 `farm.train` 的预演（只读、不发包）。

        预演只列第一条只读 panorama；领几列 / 装几节取决于那一刻的车厢状态与库存，
        预演阶段不编造（与手点「跑一轮火车」完全同一条链路）。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.train", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"火车预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以跑一轮火车")
        return preview, why, {}

    def _build_panda(self, ctx):
        """熊猫侦探社通道的预演：**在通道线程里**跑 `farm.panda` 的预演（只读、不发包）。

        预演只列第一条只读 panorama；这一轮找不找 / 买不买取决于那一刻的
        `msg_type=29`（睡觉剩余、有没有结果），预演阶段不编造
        （与手点「查侦探社」完全同一条链路）。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.panda", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"熊猫侦探社预演失败：{type(exc).__name__}: {exc}", {}
        why = ("；".join(preview.problems[:2]) if preview.problems
               else "；".join(preview.lines[:1]) or "可以查一次熊猫侦探社")
        return preview, why, {}

    # ---- 条件探针：每拍判一次「判定条件满足了没」----
    def probe_lane(self, key: str) -> lanes_mod.Probe:
        """心跳每拍（2 秒）问一句「这条通道的**判定条件**满足了没」—— 只读本地库，0 发包。

        这是「满足条件立刻执行」的入口，与「数据变没变」无关：

        | 通道 | 条件 |
        |---|---|
        | 打卡 | 今天还没打过（打过 → `done`，**连判定都不做**） |
        | 工厂 | 有锅已完工（按开工时刻算，不看快照新旧） |
        | 农田 | 有作物已成熟（按种植时刻算） |
        | 养殖 | 有产物待收 / **有动物空闲可喂** / 饲料缺口要排产（一锅 3 份） |
        | 补货 | 「能生产就生产」算得出待办（= 页面显示的那份待补货；**不含饲料厂**） |
        | 出售 | 有物品超上限且开了自动出售 |
        | 订单 | 有能提交 / 待领奖的单 |

        成本（本机实测，七条全跑 < 5ms，心跳 2 秒一次）：`tick.scan` 0.7ms、
        `plan_fill` 3.4ms、`plan_sales` 0.4ms。所以**每拍都判**，不做间隔节流 ——
        节流就等于「条件满足了还要再等几秒」，正是这次要修掉的东西。
        """
        try:
            return self._probe_lane(key)
        except Exception as exc:  # noqa: BLE001 —— 探针炸了不能带走心跳
            return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN,
                                   f"条件检查失败：{type(exc).__name__}: {exc}")

    def _probe_lane(self, key: str) -> lanes_mod.Probe:
        now = int(time.time() * 1000)
        if key == "checkin":
            return self._probe_checkin(now)
        if key == "giftbox":
            return self._probe_giftbox(now)
        if key == "ad":
            return self._probe_ad(now)
        if key == "nest":
            return self._probe_nest(now)
        if key == "market":
            return self._probe_market(now)
        if key == "npc":
            return self._probe_npc(now)
        if key == "train":
            return self._probe_train(now)
        if key == "panda":
            return self._probe_panda(now)
        if key == "secretshop":
            return self._probe_secretshop(now)
        store = None
        try:
            store = self.tick_store()
        except Exception:  # noqa: BLE001
            store = None
        if store is None:
            return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN, "本地库还没打开")
        if key in ("harvest", "factory", "feed"):
            kinds = {"harvest": (tick_mod.KIND_FIELD,),
                     "factory": (tick_mod.KIND_FACTORY,),
                     "feed": (tick_mod.KIND_ANIMAL,)}[key]
            dues, _snap = tick_mod.scan(store, now_ms=now, kinds=kinds)
            if key == "feed":
                return self._probe_feed(store, dues, now)
            hit = [due for due in dues if due.ready]
            if hit:
                return lanes_mod.ready(f"{len(hit)} 个到点（{hit[0].label}）")
            nxt = min([due.due_ms for due in dues if due.due_ms > now], default=None)
            if nxt:
                return lanes_mod.idle(
                    f"还没有到点的（下一个 {tick_mod.human_ms(nxt - now)}后）")
            return lanes_mod.idle("本地库里没有在产的东西")
        if key == "hive":
            return self._probe_hive(store, now)
        if key == "fishery":
            return self._probe_fishery(store, now)
        if key == "restock":
            tasks, notes = sp.plan_fill(store)
            if tasks:
                names = "、".join(task.name for task in tasks[:2])
                return lanes_mod.ready(f"待补货 {len(tasks)} 项（{names}）")
            return lanes_mod.idle(notes[0] if notes else "没有待补货的物品（厂位/地块都满着或原料不够）")
        if key == "sell":
            sales, notes = sp.plan_sales(store)
            if sales:
                names = "、".join(f"{sale.name} 超 {sale.count}" for sale in sales[:2])
                return lanes_mod.ready(f"{len(sales)} 种超上限（{names}）")
            return lanes_mod.idle(notes[0] if notes else "没有超上限的物品")
        if key == "orders":
            board = [order_mod.Order.from_row(row) for row in store.order_board()]
            if not board:
                return lanes_mod.idle("订单板是空的（还没取过订单）")
            finished = [order for order in board if order.finished]
            if finished:
                return lanes_mod.ready(f"{len(finished)} 单待领奖")
            picks, _notes = order_mod.plan_submit(board, order_mod.stock_map(store))
            if picks:
                return lanes_mod.ready(f"{len(picks)} 单库存够、可提交")
            return lanes_mod.idle("没有能交的单（库存不够 / 都在倒计时）")
        return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN, f"不认识的通道：{key}")

    def _probe_feed(self, store, dues, now: int) -> lanes_mod.Probe:
        """养殖：「有事可做」= **计划里真会出现**的收/喂/排产（与 `plan_auto_round` 同一份）。

        ⚠ 2026-10-25 修过一个误报：以前把 tick 扫出来的「N 只产出成熟」直接当 READY ——
        但产物收不收得进还要过**仓库上限**这一关（`trim_to_policy`）：仓库满时计划里
        一条请求都没有，执行层只能跳过 → 探针却说「有事」→ 每 8 秒白跑一轮完整预演。
        现在只认计划本身的四个计数（收产物 / 收饲料成品 / 喂 / 排产），与执行层同源；
        「到点但收不进」单独给一句 idle 原因，用户能看到是仓库满而不是通道坏了。
        """
        matured = [due for due in dues if due.ready]
        try:
            plan = animals_mod.plan_auto_round(store, now_ms=now)
        except Exception:  # noqa: BLE001 —— 计划算不出来就只认「产出成熟」
            plan = None
        feeds = len(getattr(plan, "feeds", []) or []) if plan is not None else 0
        pots = len(getattr(plan, "produces", []) or []) if plan is not None else 0
        harvest = (len(getattr(plan, "animal_harvest", []) or [])
                   + len(getattr(plan, "harvest", []) or [])) if plan is not None else 0
        if feeds or pots or harvest:
            bits = []
            if harvest:
                bits.append(f"{harvest} 份可收")
            if feeds:
                bits.append(f"{feeds} 只等着喂")
            if pots:
                bits.append(f"饲料缺 {pots} 锅要排产")
            return lanes_mod.ready("、".join(bits))
        if matured:
            return lanes_mod.idle(
                f"{len(matured)} 只产物已到点，但仓库放不下（计划里 0 条请求）—— "
                "先清仓库或提高上限，收进来才会继续喂")
        nxt = min([due.due_ms for due in dues if due.due_ms > now], default=None)
        if nxt:
            return lanes_mod.idle(f"都喂饱了（下一个产出 {tick_mod.human_ms(nxt - now)}后）")
        return lanes_mod.idle("没有动物，或都还没开始产出")

    def _probe_hive(self, store, now: int) -> lanes_mod.Probe:
        """蜂箱：「有事可做」= 有蜂箱**满箱**（或有蜜且箱里没蜜蜂）—— 0 发包，只读库。

        与执行层**同一份判据**（`farm_terrain.hive_auto_ready`），所以探针说有事，
        预演就一定有一条请求；探针说没事，这一轮连预演都不做。
        蜂箱没有 `produce_start_time` / `left_time`，排不出到期时刻，只能按箱内蜜量判 ——
        所以这里不像农田/工厂那样算「下一个到点」。
        """
        try:
            rows = fter.rows_of(store, fter.KIND_HIVE)
        except Exception:  # noqa: BLE001 —— 读库失败不该带走心跳
            return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN, "读不到蜂箱那一段")
        if not rows:
            return lanes_mod.idle("本地库里没有蜂箱（蜂箱 107001 要 Lv39）")
        hives = fter.views(fter.KIND_HIVE, rows, now_ms=now)
        ready = [one for one in hives if one["auto_ready"]]
        if ready:
            return lanes_mod.ready(
                f"{len(ready)} 只满箱可收（" + "、".join(
                    f"#{one['id']} {one['honey']} 蜜" for one in ready[:2]) + "）")
        honey = sum(one["honey"] for one in hives)
        return lanes_mod.idle(
            f"{len(hives)} 只蜂箱都在攒蜜（箱内共 {honey}，满箱 {fter.HIVE_FULL} 才收）")

    def _probe_fishery(self, store, now: int) -> lanes_mod.Probe:
        """鱼饵垂钓：「有事可做」= 现在能钓且有诱饵且海鲜低于下限，或诱饵低于下限且有厂位。

        **与执行层同一份计划**（`farm_fishery.plan_round`）—— 探针说有事，
        预演就一定排得出步骤；说没事，这一轮连预演都不做。0 发包，只读库。
        """
        try:
            plan = ffi.plan_round(store, now_ms=now)
        except Exception as error:  # noqa: BLE001 —— 读库/算计划失败不该带走心跳
            return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN,
                                   f"算不出垂钓计划：{type(error).__name__}: {error}")
        st = plan.get("state") or {}
        if plan.get("steps"):
            fishes = len(plan.get("fished") or [])
            baits = len(plan.get("baits") or [])
            bits = []
            if fishes:
                bits.append(f"钓 {fishes} 次")
            if baits:
                bits.append(f"排诱饵 {baits} 锅")
            if plan.get("harvested"):
                bits.append(f"先收 {plan['harvested']} 件")
            return lanes_mod.ready("、".join(bits) or f"{len(plan['steps'])} 步")
        if plan.get("problems"):
            return lanes_mod.idle(str(plan["problems"][0]))
        first = (plan.get("notes") or [""])[0]
        return lanes_mod.idle(first or (st.get("state_text") or "没有要做的事"))

    def _checkin_cached(self) -> dict:
        """`checkin_state.json` 的整份内容（按 `state_signature()` 一次 stat 缓存）。

        心跳 2 秒一拍，打卡 / 宝箱 / 广告三条探针读的是**同一个文件**，所以缓存抽出来共用：
        文件没变就一个字节都不重新解析（`load_state()` 是读盘 + JSON 解析）。
        """
        sig = checkin_mod.state_signature()
        cached_sig, cached_state = self._checkin_probe
        if cached_sig != sig:
            try:
                cached_state = checkin_mod.load_state()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                cached_state = {}
            self._checkin_probe = (sig, cached_state)
        return cached_state if isinstance(cached_state, dict) else {}

    @staticmethod
    def _stamp_ms(value: object) -> int:
        """`"2026-11-19 18:26:54"` → 毫秒时间戳；读不出来返回 0（调用方按「没记录」处理）。"""
        try:
            return int(datetime.strptime(str(value or ""),
                                         "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
        except (TypeError, ValueError):
            return 0

    def _probe_checkin(self, now: int) -> lanes_mod.Probe:
        """打卡：**当天打过就直接说「办完了」** —— 连预演都不做。

        用户原话：「打卡是已经想过当天就不再执行判断」。以前是「照常起一轮，
        预演读到已打卡 → 跳过」，虽然 0 发包，但每 6 小时还要白判一次、流水里
        还多一行「跳过」。现在探针读到 `punch.today == 今天` 就返回 `done`，
        `due()` 直接拒绝，一轮都不起。
        """
        state = self._checkin_cached()
        today = datetime.now().date()
        if checkin_mod.today_punched(state or {}, today=today):
            return lanes_mod.done(f"今天（{today.isoformat()}）已经想过宝宝啦，明天再说")
        return lanes_mod.ready(f"今天（{today.isoformat()}）还没打")

    def _probe_giftbox(self, now: int) -> lanes_mod.Probe:
        """农场宝箱：**条件驱动**（场上有免费箱就开），时间只做兜底复查。

        判据来自 `checkin_state.json["farm_giftbox"]` —— 每次「⟳ 获取最新数据」/
        事件采集都会 `sync_snapshot()` 把全景 `msg_type=2.gift_box` 同步进来，
        所以「现在场上有没有免费箱」本地 0 发包就判得出：

        * 有免费箱（`present and free`）→ `ready`，一轮开到「收费 / 没箱」为止；
        * 只有收费箱 → `idle`，**一个彩虹币都不花**；
        * 段为空（从没查过）→ `ready`，先拉一次全景把判据建起来。

        为什么仍要 `time_driven`：一轮会写 `checkin_state.json`，指纹必变，
        否则 `due()` 第 ④ 步会拿「数据变了」把它放行成每 2 秒一轮。
        兜底周期（`interval_ms`，60 分钟）只在判据长时间没更新时才放行一轮 ——
        这样用户关掉「自动取数」也不会永远发现不了新箱子。
        """
        segment = self._checkin_cached().get("farm_giftbox")
        segment = segment if isinstance(segment, dict) else {}
        if not segment:
            return lanes_mod.ready("还没查过宝箱 —— 先拉一次全景（只读）看场上有没有箱子")
        box = segment.get("box") if isinstance(segment.get("box"), dict) else {}
        if box.get("present") and box.get("free"):
            return lanes_mod.ready(f"场上有免费宝箱（box_id={box.get('box_id')}）—— 开掉它")
        spec = lanes_mod.LANE_BY_KEY["giftbox"]
        last = self._stamp_ms(segment.get("box_at") or segment.get("checked_at"))
        if not last:
            return lanes_mod.ready("落盘里没有箱子时间戳 —— 重查一次最稳")
        if now - last >= spec.interval_ms:
            return lanes_mod.ready(
                f"距上次看宝箱 {int((now - last) / 60_000)} 分钟 —— 兜底复查一次（只读全景）")
        left = int(math.ceil((spec.interval_ms - (now - last)) / 60_000))
        why = (f"下一个箱子要 {box.get('cost')} 个彩虹币，不花"
               if box.get("present") else "场上没箱子")
        return lanes_mod.idle(f"{why}；还差 {left} 分钟兜底复查")

    def _probe_ad(self, now: int) -> lanes_mod.Probe:
        """广告奖励：**条件驱动**（还有次数才领），时间只做兜底复查。

        次数来自 `checkin_state.json["farm_ad"].lefts_now` —— 全景 `msg_type=172.ad_leftcounts`
        每次取数由 `sync_snapshot()` 同步进来（缺 172 时退回 `msg_type=2.ad_video_left_count`）。
        `auto_claim()` 领完会把 `lefts_now` 写成领完那一刻的余量（两类都 0），
        所以领完探针自然转 idle，不会自己触发自己。

        两类都是 0 时按 `lefts_at` 走兜底周期：那几轮预演会读到「两类都是 0」而**一条包都不发**
        （`_prepare_farm_ad` 把它记成 problem → 不可发送），所以兜底几乎不花流量。

        ⚠ 服务端不校验 `play_id` —— 本质是「跳过广告直接领」，次数与奖励仍在服务端留痕。
        所以这条通道默认关闭，探针只负责判「有没有次数可领」，不做任何风险判断。
        """
        segment = self._checkin_cached().get("farm_ad")
        segment = segment if isinstance(segment, dict) else {}
        if not segment:
            return lanes_mod.ready("还没查过广告次数 —— 先拉一次全景（只读）读一次")
        lefts = far.lefts_of(segment)
        if not lefts:
            return lanes_mod.ready("本地没记着广告次数 —— 拉一次全景（只读）读一次")
        slots = [one for one in far.AD_SLOTS if one.get("auto")]
        have = [f"{one['name']} {int(lefts[one['key']])} 次" for one in slots
                if lefts.get(one["key"])]
        if have:
            return lanes_mod.ready("还有次数可领：" + "、".join(have))
        spec = lanes_mod.LANE_BY_KEY["ad"]
        last = self._stamp_ms(segment.get("lefts_at") or segment.get("checked_at"))
        if not last:
            return lanes_mod.ready("落盘里没有次数时间戳 —— 重查一次最稳")
        if now - last >= spec.interval_ms:
            return lanes_mod.ready(
                f"距上次看广告次数 {int((now - last) / 60_000)} 分钟 —— 兜底复查一次（只读）")
        left = int(math.ceil((spec.interval_ms - (now - last)) / 60_000))
        return lanes_mod.idle(f"两类次数都是 0（等每日重置）；还差 {left} 分钟兜底复查")

    def _probe_nest(self, now: int) -> lanes_mod.Probe:
        """鸟巢：**纯时间判定** —— 距上次刷新满 30 分钟就 `ready`，否则 `idle`。

        为什么不能像别的通道那样「条件满足就跑」：鸟巢的存量只存在服务端，
        本地那份 `farm_nest` 只是上一轮的快照，判不出「现在有几件」。
        所以这里改成时间驱动，节奏取自 `lover_lanes` 的 spec（单一数据源，
        改一处就是改全部），配合 `LaneSpec.time_driven` 顶住「数据指纹变了」的放行。

        缓存：心跳 2 秒一拍，不能每次都读 JSON —— 按 `state_signature()`（一次 stat）
        缓存，文件没变就直接用上次的结论。
        """
        sig = checkin_mod.state_signature()
        cached_sig, segment = self._nest_probe
        if cached_sig != sig:
            try:
                segment = fnest.state_of()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                segment = {}
            self._nest_probe = (sig, segment)
        interval_ms = int(lanes_mod.LANE_BY_KEY["nest"].interval_ms)
        if not segment:
            return lanes_mod.ready("还没查过鸟巢 —— 第一轮先拉一次 nestlist")
        try:
            last = datetime.strptime(str(segment.get("checked_at") or ""),
                                     "%Y-%m-%d %H:%M:%S")
            last_ms = int(last.timestamp() * 1000)
        except (TypeError, ValueError):
            return lanes_mod.ready("上次检查时间读不出来 —— 重查一次最稳")
        wait = interval_ms - (now - last_ms)
        if wait > 0:
            return lanes_mod.idle(f"还差 {int(math.ceil(wait / 60_000))} 分钟"
                                  f"（每 {interval_ms // 60_000} 分钟刷一次）")
        ready_nests = [n for n in segment.get("nests") or [] if n.get("ready")]
        age = int((now - last_ms) / 60_000)
        if ready_nests:
            return lanes_mod.ready(f"到点（距上次 {age} 分钟），上次快照有 "
                                   f"{len(ready_nests)} 巢有存量")
        return lanes_mod.ready(f"到点（距上次 {age} 分钟）")

    def _probe_market(self, now: int) -> lanes_mod.Probe:
        """市场：**纯时间判定，但节奏来自服务端** —— `next_refresh_time` 到了才 `ready`。

        为什么不能条件驱动：市场刷新点是服务端定的（37097 查询时回 23:00 整，买完再查
        仍是 23:00），本地猜不出来；而且每跑一轮都会写 `checkin_state.json`，
        指纹必变 → 不挂 `time_driven` 就会每 2 秒自己触发自己。

        判定顺序：
        1. 从来没查过 → `ready`（第一轮先拉一次，把刷新点记下来）；
        2. 3 分钟内刚查过 → `idle`（防「服务端还没刷、本地却发现到点」时空转）；
        3. 现在还没到刷新点 → `idle`（显示还差多久 / 具体几点）；
        4. 到点 → `ready`。
        """
        sig = checkin_mod.state_signature()
        cached_sig, segment = self._market_probe
        if cached_sig != sig:
            try:
                segment = fmkt.state_of()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                segment = {}
            self._market_probe = (sig, segment)
        if not segment:
            return lanes_mod.ready("还没查过市场 —— 第一轮先拉一次 market/query")
        last_ms = int(segment.get("last_query_ms") or 0)
        cooldown = int(lanes_mod.LANE_BY_KEY["market"].recheck_ms)
        if last_ms and now - last_ms < cooldown:
            left_ms = cooldown - (now - last_ms)
            return lanes_mod.idle(f"刚查过（{int(math.ceil(left_ms / 60_000))} 分钟内不再查），"
                                  "等刷新点")
        refresh_ms = int(segment.get("next_refresh_ms") or 0)
        if refresh_ms and now < refresh_ms:
            return lanes_mod.idle(
                f"{fmkt.refresh_text(refresh_ms)} 才刷新"
                f"（{fmkt.refresh_in(refresh_ms, now_ms=now)}）")
        return lanes_mod.ready(
            f"已到刷新点（{fmkt.refresh_text(refresh_ms) if refresh_ms else '时间未知'}），"
            "拉最新货架")

    def _probe_npc(self, now: int) -> lanes_mod.Probe:
        """小动物订单：**纯时间判定** —— 距上次刷新满 10 分钟就 `ready`。

        为什么不能条件驱动：订单「到场」是服务端按绝对时刻推的
        （`appear_left_time` 递减到 0 才 `initNPC`），本地那份 `farm_npc` 只是
        上一轮快照，判不出「下一单什么时候来」；而且每跑一轮都会写
        `checkin_state.json` → 指纹必变，不挂 `time_driven` 就每 2 秒自触发。

        到场的单用上一轮快照就能说清（页面文案用），但**要不要跑**只看时间。
        """
        sig = checkin_mod.state_signature()
        cached_sig, segment = self._npc_probe
        if cached_sig != sig:
            try:
                segment = fnpc.state_of()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                segment = {}
            self._npc_probe = (sig, segment)
        interval_ms = int(lanes_mod.LANE_BY_KEY["npc"].interval_ms)
        if not segment:
            return lanes_mod.ready("还没查过小动物订单 —— 第一轮先拉一次全景")
        try:
            last = datetime.strptime(str(segment.get("checked_at") or ""),
                                     "%Y-%m-%d %H:%M:%S")
            last_ms = int(last.timestamp() * 1000)
        except (TypeError, ValueError):
            return lanes_mod.ready("上次检查时间读不出来 —— 重查一次最稳")
        wait = interval_ms - (now - last_ms)
        if wait > 0:
            return lanes_mod.idle(f"还差 {int(math.ceil(wait / 60_000))} 分钟"
                                  f"（每 {interval_ms // 60_000} 分钟扫一次）")
        arrived = [one for one in segment.get("orders") or [] if one.get("arrived")]
        age = int((now - last_ms) / 60_000)
        if arrived:
            return lanes_mod.ready(f"到点（距上次 {age} 分钟），上次快照有 "
                                   f"{len(arrived)} 单已到场")
        return lanes_mod.ready(f"到点（距上次 {age} 分钟）")

    def _probe_train(self, now: int) -> lanes_mod.Probe:
        """火车：**条件优先**（有奖可领 / 货够可装），10 分钟兜底。

        2026-10-25 改：以前是纯时间驱动「满 10 分钟才跑」，于是页面上一眼就能看到的
        「2 节可领奖」要白等最多 10 分钟 —— 用户反馈「车厢信息更新不及时」。

        为什么现在敢条件驱动（当初不敢的三个理由都消掉了）：

        * 「一轮写状态文件 → 指纹必变 → 自己触发自己」：探针**根本不看数据指纹**
          （`due()` 里 `time_driven` 只管「探针说没事」的情况），`probe_hold_until`
          还会按住「探针说有事、预演却说没事」的误报；
        * 「领奖后本地还写着可领」：`auto_run` 现在把领奖回执里的新 `box_list`
          直接合进落盘状态，领完这一节就不再是「可领奖」；
        * 真正判不出的只有「发车回来没 / 新需求什么时候到」—— 那部分留给 10 分钟兜底。

        回执缺失（服务端没回 127）时最坏情况是：探针还说可领 → 多跑一轮完整预演 →
        0 发包 → `probe_hold_until` 按住 90 秒，不构成死循环。
        """
        sig = checkin_mod.state_signature()
        cached_sig, segment = self._train_probe
        if cached_sig != sig:
            try:
                segment = ftr.state_of()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                segment = {}
            self._train_probe = (sig, segment)
        interval_ms = int(lanes_mod.LANE_BY_KEY["train"].interval_ms)
        if not segment:
            return lanes_mod.ready("还没查过火车 —— 第一轮先拉一次全景")
        trains = segment.get("trains") or []
        ready = sum(len(one.get("ready_slots") or []) for one in trains)
        if ready:
            return lanes_mod.ready(f"有 {ready} 节车厢可领奖（纯收益，条件满足就跑）")
        loadable = 0
        for train in trains:
            if not train.get("is_unlock") or train.get("train_status") != 0:
                continue
            for box in train.get("boxes") or []:
                if box.get("box_status") == 0 and int(box.get("count") or 0):
                    if int(box.get("stock") or 0) >= int(box.get("count") or 0):
                        loadable += 1
        if loadable:
            return lanes_mod.ready(f"有 {loadable} 节车厢货够、可以装箱（条件满足就跑）")
        try:
            last = datetime.strptime(str(segment.get("checked_at") or ""),
                                     "%Y-%m-%d %H:%M:%S")
            last_ms = int(last.timestamp() * 1000)
        except (TypeError, ValueError):
            return lanes_mod.ready("上次检查时间读不出来 —— 重查一次最稳")
        wait = interval_ms - (now - last_ms)
        if wait > 0:
            empty = sum(len(one.get("empty_slots") or []) for one in trains)
            extra = f"（{empty} 节待装但货不够，已交给排产）" if empty else ""
            return lanes_mod.idle(f"没有可领 / 可装的车厢{extra}；还差 "
                                  f"{int(math.ceil(wait / 60_000))} 分钟再看一眼"
                                  f"（每 {interval_ms // 60_000} 分钟兜底扫一次）")
        age = int((now - last_ms) / 60_000)
        return lanes_mod.ready(f"到点（距上次 {age} 分钟）—— 看一眼有没有新车厢")

    def _probe_secretshop(self, now: int) -> lanes_mod.Probe:
        """神秘商店：**每天 20:00 刷新** —— 到了刷新点（或从没查过）就该跑一轮。

        为什么是时间驱动：商品内容只在服务端（本地那份是上一轮快照），判不出
        「现在刷新了新货」；一轮又会写 `checkin_state.json`（指纹必变），
        条件驱动会自己触发自己。所以只认落盘里那个 `next_refresh_ms`。
        """
        try:
            segment = fss.state_of()
        except Exception:                        # noqa: BLE001 —— 状态文件坏了不带走心跳
            return lanes_mod.Probe(lanes_mod.PROBE_UNKNOWN, "读不到神秘商店落盘")
        if not segment:
            return lanes_mod.ready("还没查过神秘商店 —— 拉一次（只读）看今天有什么")
        due = segment.get("next_refresh_ms")
        if not due:
            return lanes_mod.ready("落盘里没有刷新点 —— 重新拉一次（只读）")
        gap = int(due) - now
        if gap <= 0:
            return lanes_mod.ready(f"已过刷新点（{fss.fmt_refresh(due, now_ms=now)}）—— 换新一批")
        return lanes_mod.idle(
            f"下次刷新 {fss.fmt_refresh(due, now_ms=now)}（还差约 {max(1, gap // 60000)} 分钟）")

    def _probe_panda(self, now: int) -> lanes_mod.Probe:
        """熊猫侦探社：**条件优先**（睡醒 / 有结果 / 该找物），时间只做兜底。

        与火车 / 小动物不同，这一条判得出「什么时候该动」：

        * 睡觉中 → `sleep_left_time` 换算成绝对醒来时刻，**醒之前一律不动**
          （这就是用户说的「两小时间隔」—— 不是 find 的冷却，是买完要睡）；
        * 有结果 → 立刻买（结果只有 3 小时，过期白找）；
        * 没结果且醒着 → 该 find（名单空就什么都不做）。

        所以它照样挂 `time_driven`（防「一轮写一次状态文件 → 指纹必变 → 自己触发自己」），
        但探针能说清「还差多久」，不是死等 10 分钟的固定间隔。
        """
        stamp = checkin_mod.state_signature()
        watch_stamp = _file_stamp(fpd.watch_path())
        key = f"{stamp}|{watch_stamp}"
        cached_key, segment, watch = self._panda_probe
        if cached_key != key:
            try:
                segment = fpd.state_of()
            except Exception:  # noqa: BLE001 —— 状态文件坏了不该把心跳带走
                segment = {}
            try:
                watch = fpd.load_watch()
            except Exception:  # noqa: BLE001
                watch = dict(fpd.WATCH_DEFAULTS, items=[])
            self._panda_probe = (key, segment, watch)
        if not segment:
            return lanes_mod.ready("还没查过熊猫侦探社 —— 第一轮先拉一次全景")
        if not watch.get("enabled"):
            return lanes_mod.idle("`panda_watch.json` 的总开关关着（自动寻找 / 自动购买都不做）")

        info = segment.get("info") or {}
        offers = segment.get("offers") or []
        target = fpd.target_item(watch)
        if not info.get("hired"):
            # 未雇佣：**绝不自动花彩虹币**。只按 10 分钟刷一次状态，
            # 这样在游戏里手动雇佣之后，这边能自己发现。
            interval_ms = int(lanes_mod.LANE_BY_KEY["panda"].interval_ms)
            try:
                last_ms = int(datetime.strptime(str(segment.get("checked_at") or ""),
                                                "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
            except (TypeError, ValueError):
                return lanes_mod.ready("上次检查时间读不出来 —— 重查一次最稳")
            wait = interval_ms - (now - last_ms)
            if wait > 0:
                return lanes_mod.idle(f"未雇佣 —— 只刷新状态（还差 {int(math.ceil(wait / 60_000))} "
                                      f"分钟；**不会自动雇佣**）")
            return lanes_mod.ready("未雇佣 —— 刷新一次状态（不会自动雇佣）")

        if info.get("sleeping"):
            wake = int(info.get("wake_at_ms") or 0)
            if wake > now:
                return lanes_mod.idle(f"睡觉中，还要 {fpd.fmt_duration(wake - now)}"
                                      f"（{fpd.fmt_clock(wake)} 醒）")
            return lanes_mod.ready(f"睡醒了（{fpd.fmt_clock(wake)} 之后）—— 拉一次全景确认")

        if info.get("has_result"):
            if not watch.get("auto_buy"):
                return lanes_mod.idle(f"有结果待买（{len(offers)} 档），但「自动购买」关着")
            if not offers:
                return lanes_mod.ready("有结果，但本地没有报价 —— 先拉一次全景（在游戏里找的？）")
            best = offers[0]
            return lanes_mod.ready(
                f"有结果待买 {len(offers)} 档（最多 {best.get('count')} 件 / "
                f"{best.get('coin')} 金币）｜到 {fpd.fmt_clock(info.get('result_deadline_ms'))} 过期")

        if not watch.get("auto_find"):
            return lanes_mod.idle("可以寻找，但「自动寻找」关着")
        if not target:
            return lanes_mod.idle("名单是空的 —— 什么都不找（先选一件要找的物品）")
        blocked = int(segment.get("no_offer_at_ms") or 0)
        if blocked and now - blocked < 30 * 60_000:
            return lanes_mod.idle(f"上次找 {fpd.item_label(segment.get('target_item_id') or target)} "
                                  f"没报价，{fpd.fmt_duration(30 * 60_000 - (now - blocked))}后再试")
        return lanes_mod.ready(f"可以去寻找：{fpd.item_label(target)}")

    def source_signature(self) -> str:
        """本地数据「变没变」的廉价指纹：库文件 stat + 当前快照 id/时刻。

        ⚠ 它只是**唤醒机制**，不是执行条件（2026-10-19 起，见 `lover_lanes.Probe`）：
        数据一变，条件不满足的通道也会重算一次（防止服务端状态被游戏里手动改过、
        而本地还停在旧结论）；但**条件已满足的通道根本不看它**，该跑就跑。

        只做一次 stat 加一次 SELECT，**不读业务表、不发包** —— 心跳 2 秒调一次，
        开销必须接近零。
        """
        parts = [lanes_mod.db_signature(self.db_path)]
        store = None
        try:
            store = self.tick_store()
        except Exception:  # noqa: BLE001 —— 库还开不了：指纹里就没有快照那段
            store = None
        if store is not None:
            try:
                snap = store.current_snapshot() or {}
                parts.append(f"{snap.get('id')}:{snap.get('taken_ms')}")
            except Exception:  # noqa: BLE001
                pass
        # 打卡状态也算「本地数据变了」：打完卡 / 手动刷新后，页面要立刻重画。
        # 它只是一个 stat（checkin_state.json），不在农场库里 —— 所以单独一段。
        parts.append(checkin_mod.state_signature())
        return "|".join(parts)

    def data_signature(self) -> str:
        """**通道闸门专用**的「真数据」指纹：快照 id/时刻 + 打卡状态，**不含库文件 stat**。

        为什么不能直接拿 `source_signature()` 给闸门用（2026-10-25 排查「订单不自动提交」）：

        * `source_signature()` 为了「回写后界面热刷新」**故意**把 WAL 的 stat 算进去 ——
          这是它的职责（写操作回写不改快照 id，但页面必须跟着重画）；
        * 可通道线程每 2 秒各开一次库连接，WAL 的 mtime 跟着抖（实测 10 拍里变 5 次）——
          闸门因此以为「有新数据」，每一拍都把「上一轮跳过 → 90 秒内别再查」的节流和
          「探针误报按住期」全部作废；
        * 于是 harvest / factory / feed / restock 四条通道**每 2 秒白跑一轮**（skipped、
          0 发包），把 3 个并发名额占满 + 同组互斥压着订单 —— 订单探针明明确认
          「有单可提交」，就是永远排不上线程。

        语义指纹只认「快照换了吗 / 打卡状态变了吗」：新快照 = 真有新数据（游戏里改过、
        写操作带回的 query 响应落库），该唤醒；连接开合引起的 WAL 抖动 = 噪音，不该唤醒。
        条件满足的通道**根本不看指纹**（探针每拍都判，见 `lover_lanes.Probe`）。
        """
        parts: list[str] = []
        try:
            store = self.tick_store()
        except Exception:  # noqa: BLE001 —— 库还开不了：指纹里就没有快照那段
            store = None
        if store is not None:
            try:
                snap = store.current_snapshot() or {}
                parts.append(f"{snap.get('id')}:{snap.get('taken_ms')}")
            except Exception:  # noqa: BLE001
                pass
        parts.append(checkin_mod.state_signature())
        return "|".join(parts)

    def dispatch_lanes(self) -> None:
        """心跳里调用：谁到点了谁就**各起一条线程**，互相不等。

        以前这里是四个 `maybe_auto_*` 串行调用，共用 `self._acting` 与一个 ActionWorker ——
        收工厂发 5 条请求的那几秒，农田熟了也收不了。现在：

        * **先判条件**：`probe_lane()` 每拍读一次本地库（0 发包、毫秒级），
          判定条件一满足就立刻起一轮 —— 与「数据变没变」无关；
        * 条件不满足才用 `source_signature()` 的指纹 / 本地到点时刻省掉完整预演；
        * 决定要跑 → `start_lane()` 起一条 `LaneWorker`，**立刻返回**，不占主线程；
        * 一条通道同时只跑一轮（板子里 `busy`），不同通道并发（上限 `lanes_mod.MAX_PARALLEL`）。
        """
        # 回收「线程已结束但没把结果发回来」的名额（信号丢失 / 窗口正在关）：
        # 不回收的话这条通道会被 `busy` 永久卡死，表现就是「这条自动化再也不动了」。
        for key, worker in list(self._lane_threads.items()):
            try:
                finished = worker.isFinished()
            except RuntimeError:      # C++ 对象已析构
                finished = True
            if not finished:
                continue
            self._lane_threads.pop(key, None)
            if self.lanes.state(key).busy:
                self.lanes.mark_done(key, ok=False, failed=True,
                                     text="线程结束后没回结果，已回收名额")
        # 启动同步没结束就别动（见 __init__ 里 09:10 那次 20002 的由来）。
        # ⚠ 打卡 / 鸟巢 / 市场通道**不等农场同步**：打卡走小程序链路（mp/tree），
        #   鸟巢走农场 sig 但只发一条 `nestlist`、不依赖本地快照；市场同理
        #   （`market/query` 自带货架，余额另拉一次全景）—— 游戏没开、
        #   本地 panorama 快照取不回来的时候，这三条照样该跑。
        settled, wait_why = self._sync_settled()
        if not settled:
            for spec in lanes_mod.LANES:
                if spec.key in ("checkin", "nest", "market", "npc", "train"):
                    continue
                if self._lane_reasons.get(spec.key) != wait_why:
                    self._log_lane(spec.key, "hold", wait_why)
                    self._lane_reasons[spec.key] = wait_why
        # 「数据变了没有」的廉价指纹：purely 文件 stat + 快照 id（不读表、不发包）。
        # 通道不再按时间排队，而是**数据一变就判**；同一份数据只等到点或兜底复算。
        # ⚠ 闸门用语义指纹（`data_signature`）：文件 stat 会被通道线程自己开库抖动污染
        #   （2026-10-25），拿它当「新数据」会把跳过节流每拍作废 → 四条通道空转占满并发。
        src_sig = self.data_signature()
        for spec in lanes_mod.LANES:
            if spec.key in self._lane_threads:
                continue
            if not settled and spec.key not in ("checkin", "nest", "market", "npc", "train"):
                continue
            enabled = self.lane_enabled(spec.key)
            # ★ **条件驱动**：每拍先做一次廉价条件检查（只读本地库、0 发包）。
            #   条件满足 → 立刻起一轮，不看数据指纹、不等到点时刻；
            #   条件不满足 → 才用指纹/到点/兜底复算省掉完整预演。
            probe = self.probe_lane(spec.key) if enabled else None
            if probe is not None:
                self.lanes.note_probe(spec.key, probe)
            ok, why = self.lanes.due(spec.key, enabled=enabled, src_sig=src_sig,
                                     probe=probe)
            # 「没起」的原因也留痕（**只在种类变化时写**，不然每 2 秒一条太吵）：
            # 用户问「开了为什么不动」时，这里能直接看出是没到点、并发满、还是开关关着。
            # 比较时把数字抹掉（"还差 12 秒" → "还差 # 秒"），否则倒计时每拍都算「变化」。
            reason_key = re.sub(r"\d+", "#", why)
            if self._lane_reasons.get(spec.key) != reason_key:
                self._log_lane(spec.key, "hold" if not ok else "start", why)
            self._lane_reasons[spec.key] = reason_key
            if ok:
                self.start_lane(spec)
        self.update_tick_label()

    def _log_lane(self, key: str, status: str, why: str, *,
                  requests: int = 0, ms: int = 0) -> None:
        """通道流水（`data/accounts/<id>/journal/lane_log.jsonl`）：连「为什么没起」和「跳过了」都记。

        ⚠ 按账号分（2026-10-19）：多开时两个窗口各写各的，`tail` 一份日志就是那个号的全部动作；
        以前是共用的 `data/lane_log.jsonl`，两个号混在一起，排查时分不清是谁的 20002。
        """
        try:
            with paths.LANE_LOG_PATH.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps({"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                     "account": paths.ACTIVE_ACCOUNT,
                                     "lane": key, "status": status, "why": why,
                                     "requests": int(requests or 0),
                                     "ms": int(ms or 0)}, ensure_ascii=False) + "\n")
        except OSError:
            pass
        # 这个文件是「只写不读」的排查材料，跑几天就能上百 MB（2026-10-25：6 天 194MB）。
        # 每 500 行复查一次大小（一次 stat；没超上限直接返回），超了按天/按大小切。
        self._lane_log_writes += 1
        if self._lane_log_writes % 500 == 0:
            try:
                retention_mod.rotate_lane_log(paths.LANE_LOG_PATH)
            except Exception:  # noqa: BLE001 —— 切不动就算了，绝不能影响通道调度
                pass

    def start_lane(self, spec) -> None:
        """起一条通道线程（自带库连接，跑完把结果发回主线程）。"""
        self.lanes.mark_start(spec.key)
        ctx = self._action_ctx
        worker = LaneWorker(spec, lambda ctx_: self.build_lane(spec.key, ctx_),
                            db_path=self.db_path,
                            token=getattr(ctx, "token", None),
                            fv=getattr(ctx, "fv", None),
                            timeout=self.fetch_timeout, parent=self)
        worker.round_done.connect(self.on_lane_done)
        self._lane_threads[spec.key] = worker
        self.lbl_message.setStyleSheet("color:#185FA5;")
        self.lbl_message.setText(f"⏳ {spec.label}：这一轮开始跑（通道线程，不挡其它事）")
        worker.start()

    # 服务端「本地状态已经不对了」的失败（实测 20002 的 error_msg：
    # 「啊哦，另一半似乎已经用掉了你需要的物品…重进游戏同步下数据吧！」）
    # 20006「农场状态错误」= 地块状态和本地库对不上（种到已经种过的地上），
    # 与 20002 一样：重试一百次都还是同一个错，只能取一次最新数据。
    DESYNC_HINTS = ("另一半", "同步", "用掉", "已经收过", "20002", "20006", "农场状态")

    def looks_desync(self, result: dict, why: str) -> bool:
        """这轮失败是不是「本地库跟服务端不同步」——不同步只能取一次最新数据，重试没用。

        为什么必须单独认：地块在游戏里被收掉了，本地库还记着「已成熟」→ 每 20 秒
        发一条必然 20002 的收获，攒满失败连击后长退避，看起来就是「自动化又不动了」。
        服务端自己在 error_msg 里就说了「重进游戏同步下数据」——我们照做即可。
        """
        text = str(why or "")
        for line in (result or {}).get("errors") or ():
            text += " " + str(line)
        return any(hint in text for hint in self.DESYNC_HINTS)

    def on_lane_done(self, key: str, result: dict) -> None:
        """通道线程跑完（**一定回到主线程**）：记运行态 → 状态行 → 合并刷新界面。"""
        self._lane_threads.pop(key, None)
        spec = lanes_mod.LANE_BY_KEY.get(key)
        status = str((result or {}).get("status") or "failed")
        why = str((result or {}).get("why") or "")
        outcome = (result or {}).get("outcome")
        # 最终定性交给 `lane_status_after()`（`20003 厂位已满` 是良性竞争 → 跳过不退避）
        status, why, _benign = lane_status_after(result)
        if _benign and isinstance(result, dict):
            info = result.get("info")
            if not isinstance(info, dict):
                info = {}
                result["info"] = info
            info["need_refresh"] = True          # 厂位状态已变，取一次数据对齐
        # 每轮都留一行（连「跳过」也记）：用户问「开着为什么不动」时，看这里就知道
        # 是没到点、开关关着、还是预演自己说「没事可做」。
        self._log_lane(key, status, why,
                       requests=int((result or {}).get("requests") or 0),
                       ms=int((result or {}).get("ms") or 0))
        info = (result or {}).get("info")
        if not isinstance(info, dict):
            info = {}
        requests_sent = int((result or {}).get("requests") or 0)
        next_due = info.get("next_due_ms")
        # ⚠ 指纹要**在本轮回写之后**取（下面 refresh 之前的这一刻最接近真实状态）：
        # 用开跑前的指纹会把「自己刚写进去的结果」当成「新数据」，下一拍立刻再跑一遍。
        # 闸门用语义指纹（快照 id/时刻）：WAL stat 会被各通道开库抖动污染（见 data_signature）。
        sig_now = self.data_signature()
        if status == "skipped":
            self.lanes.mark_done(key, ok=False, text=why, requests=0,
                                 next_due_ms=next_due, src_sig=sig_now)   # 跳过不算失败、不退避
        else:
            self.lanes.mark_done(key, ok=(status == "ok"), text=why,
                                 failed=(status != "ok"), requests=requests_sent,
                                 next_due_ms=next_due, src_sig=sig_now)
        if spec is None:
            return
        # 这轮「只排工厂、没补种」或「因为快照旧而跳过」→ 对齐一次数据，
        # 否则下一拍还是同一份旧地块，永远种不进去（20006「农场状态错误」）。
        # 这里**不再按分钟限流**：快照旧就是失步，失步就该立刻对齐（合并窗口在 refresh_now 里）。
        if bool((result or {}).get("info", {}).get("need_refresh")):
            self.refresh_now("补货前对齐地块信息（快照太旧）")
        if status == "skipped":
            if key == "harvest":
                self._handle_harvest_skip(why, (result or {}).get("info", {}).get("gate"))
            elif why:
                self._lane_reasons[key] = re.sub(r"\d+", "#", why)
        elif status == "ok":
            self.lbl_message.setStyleSheet("color:#27500A;")
            self.lbl_message.setText(f"✔ {spec.label}：{why}")
            if key == "harvest":
                self._mark_auto_result(True, outcome)
            if key == "factory":
                self._auto_factory_fail_code = ""
        else:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"⚠ {spec.label}：{why}")
            if key == "harvest":
                self._mark_auto_result(False, outcome, error=why)
            elif key == "factory" and auto_mod.is_capacity_error(why):
                self._auto_factory_full_until = int(time.time() * 1000) + 60_000
                self._auto_factory_fail_code = auto_mod.CODE_WAREHOUSE_FULL
            # 本地库与服务端不同步 → 重试一百次也一样，直接取一次最新数据对齐。
            # ★ 这是「服务器数据不匹配」这条触发条件的主路径，**不等任何时间间隔**。
            # ⚠ 打卡失败（网络 / token 过期）与农场数据无关：拿它去触发农场采集
            #    只会白发一条 panorama，解决不了任何问题。
            if key == "checkin":
                pass
            elif self.looks_desync(result, why):
                self.lbl_message.setText(
                    f"⚠ {spec.label}：本地状态和服务端对不上了（{why}）——"
                    "先取一次最新数据对齐，再继续")
                self.refresh_now("本地状态与服务端不同步")
            elif not auto_mod.is_capacity_error(why) and not is_server_refusal(result, why):
                # 其余「操作失败」也是自动采集的触发条件：失败说明本地库可能已经过时，
                # 先对齐一次再重试（合并窗口 + 连续失败退避都在 refresh_now 里）。
                # 但「服务端明确不受理」（如 20145 槽位未开放）不算 —— 本地库再新也一样被拒。
                self.refresh_now(f"{spec.label}失败，先对齐一次")
        self.schedule_lane_reload()
        self.update_tick_label()

    def _handle_harvest_skip(self, why: str, gate) -> None:
        """农田这轮没跑：闸门说「快照旧 / 仓库满」时按节流探一次最新数据。

        ⚠ 2026-10-17 的坑：以前判 `CODE_STALE` 直接跳过，于是快照一放旧（>5 分钟）
        就再也不会自动收；仓库满也是同理（清库存常常是在**游戏里**做的，本地库不会自己变）。
        """
        code = str(getattr(gate, "code", "") or "")
        if code == auto_mod.CODE_WAREHOUSE_FULL:
            text = f"自动收获暂停：{why}"
            if text != self._full_gate_text:      # 只在文案变化时写，别盖掉用户看的
                self._full_gate_text = text
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText(text)
        elif code == auto_mod.CODE_STALE:
            text = f"自动收获：{why}"
            if text != self._full_gate_text:
                self._full_gate_text = text
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText(text)
        if gate is None or not getattr(gate, "need_refresh", False):
            return
        now = int(time.time() * 1000)
        if code == auto_mod.CODE_WAREHOUSE_FULL:
            # 仓库满是**等待态**，不是操作失败：每 2 秒探一次毫无意义，
            # 用递退 3 → 6 → 5 分钟封顶（长期满仓也别把本小时的 60 次配额吃光）。
            gap = min(STALE_FETCH_MIN_MS * (2 ** min(int(self._full_probes), 2)), 5 * 60 * 1000)
            if now - int(getattr(self, "_stale_fetch_at", 0)) < gap:
                return
            self._stale_fetch_at = now
            self._full_probes = int(self._full_probes) + 1
            self.refresh_now("仓库满、探一下空间腾出来没有")
            return
        # 其余（快照旧到种不下去 / 本地推算到期）都是**纠错**：立刻取，不受时间限定
        self._stale_fetch_at = now
        self.refresh_now("农田有到点地块、快照偏旧")

    def schedule_lane_reload(self, *, delay_ms: int = LANE_RELOAD_DELAY_MS) -> None:
        """多条通道同时结束时**合并成一次**刷新（不然 6 条通道 = 6 次全量重规划）。

        与以前不同的两点：

        * 定时器**只建一次**（以前每次调用 new 一个 QTimer，长跑一天会攒一堆）；
        * 挨得太近的刷新不是「丢掉」而是**往后顺延**（`LANE_RELOAD_MIN_GAP_MS`），
          保证最后一次变动一定会显示出来，又不是每个数据包都重画一遍。
        """
        if self._lane_reload_timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._lane_reload_now)
            self._lane_reload_timer = timer
        timer = self._lane_reload_timer
        now = int(time.time() * 1000)
        wait = int(delay_ms)
        gap = now - int(self._lane_reload_at or 0)
        if gap < LANE_RELOAD_MIN_GAP_MS:
            wait = max(wait, LANE_RELOAD_MIN_GAP_MS - gap)
        if timer.isActive():
            return                  # 已经有一次在路上：让它把这次变动一起带上
        timer.start(wait)

    def _lane_reload_now(self) -> None:
        if self._closing:
            return
        self._lane_reload_at = int(time.time() * 1000)
        _t0 = time.time()
        stats = None
        reason = str(getattr(self, "_board_reload_reason", "") or "通道跑完")
        self._board_reload_reason = ""
        try:
            stats = self.load_source(self.current_target(), reason=reason, auto=True)
        except Exception:  # noqa: BLE001 —— 刷新失败不影响已经落库的结果
            pass
        # 把「改了几页、重建了几页」记进通道日志：界面到底有没有白闪，事后能查
        detail = "重建页面"
        if isinstance(stats, dict):
            detail = (f"就地更新：改 {stats.get('patched', 0)} 页 / "
                      f"没变 {stats.get('unchanged', 0)} 页 / 重建 {stats.get('rebuilt', 0)} 页")
        self._log_lane("board", "reload", detail, ms=int((time.time() - _t0) * 1000))

    def lane_status_rows(self) -> list[list[str]]:
        """「自动化通道状态」表：一行一条通道（页面与自检都读它）。

        2026-10-19 口径（用户提问「为什么是数据变了立刻执行，不是满足判定条件」后改）：
        显示的是**判定条件**与**这一拍的探针结论**，不再写「数据变了立刻跑」——
        那是唤醒机制，写在「触发方式」里会被读成「数据不变就不动」。

        今日计数分两列口径：`判定 N 次`（纯本地，含跳过）与 `发包 N 轮`
        （真发了请求的轮次，只有这个才受最小间隔与每日上限约束）。
        """
        rows = []
        for spec in lanes_mod.LANES:
            state = self.lanes.state(spec.key)
            enabled = self.lane_enabled(spec.key)
            if not enabled:
                now_text = "—（开关关着，不判）"
            elif state.busy:
                now_text = "⏳ 跑着"
            elif state.probe_state == lanes_mod.PROBE_READY:
                now_text = "● " + (state.probe_text or "条件已满足")
            elif state.probe_state == lanes_mod.PROBE_DONE:
                now_text = "✔ " + (state.probe_text or "今天已办完")
            elif state.probe_text:
                now_text = "○ " + state.probe_text
            else:
                now_text = "—"
            rows.append([
                spec.label,
                "开" if self.lane_enabled(spec.key) else "关",
                now_text,
                state.last_text or "—",
                f"{state.rounds_today} 次 · {state.sends_today} 发",
                spec.trigger or "条件满足即执行",
            ])
        return rows

    # ---- 倒计时跟着走：秒级、只重算当前页、零发包 ----
    def maybe_refresh_countdown(self) -> None:
        """让「剩余 X」跟着墙钟走：**零发包、零读库、只重算当前页**。

        ⚠ 2026-10-20 起它**不再受「本地计时」开关控制**（用户问「本地计时到点自动重画还有
        必要保留吗」）：那个开关管的是**自动化**要不要按本地推算去收（会发包），跟「界面上的
        数字要不要走」是两件事。混在一起时，把本地计时一关，农田/果树的倒计时就直接冻住 ——
        表现就是「状态刷新不及时」。

        现在的口径：**只要窗口看得见，倒计时就一直走**（它不发包、不写库，成本≈0）；
        窗口最小化/隐藏时停（没人看，别烧 CPU）。要排查就用 `--no-countdown`。

        * 数据用**内存里那份报文**（`_last_doc`），不读库；
        * 只重算**当前页**（且只在那几页里），其它页一个控件都不碰；
        * 操作行（`actions` 块要读库）默认**沿用上一份**，每
          `COUNTDOWN_ACTIONS_EVERY` 次（≈10 秒）才重算一次；
        * 正在执行操作时不动（避免把用户正在点的按钮换掉）。
        """
        if self._acting or not getattr(self, "countdown_refresh", True):
            return
        if not self.isVisible() or self.isMinimized():
            return
        now = int(time.time() * 1000)
        if self._countdown_at and now - self._countdown_at < COUNTDOWN_REFRESH_MS:
            return
        self._countdown_at = now
        try:
            self.refresh_countdown_page()
        except Exception:  # noqa: BLE001 —— 重画失败不能影响计时/操作
            pass

    def refresh_countdown_page(self) -> str:
        """只重算当前页并就地热更新 → 返回 `unchanged/patched/rebuilt/skipped`。

        纯本地：不读库、不发包。非农田/工厂页直接 `skipped`。
        """
        page_id = self.current_page_id()
        if page_id not in COUNTDOWN_PAGES:
            return "skipped"
        doc = getattr(self, "_last_doc", None)
        view = self._views.get(page_id)
        if doc is None or view is None:
            return "skipped"
        builder = next((func for pid, func, _owns in PAGE_BUILDERS if pid == page_id), None)
        if builder is None:
            return "skipped"
        old = view.item
        self._countdown_ticks += 1
        try:
            fresh = builder(doc, catalog_mod.get_catalog(), self.meta)
        except Exception:  # noqa: BLE001 —— 单页算崩了不该拖垮整个窗口
            return "skipped"
        if (self._countdown_ticks % COUNTDOWN_ACTIONS_EVERY == 0
                and self._action_ctx is not None):
            try:
                fresh = attach_actions(fresh, self._action_ctx)
            except Exception:  # noqa: BLE001
                fresh = self._keep_action_blocks(fresh, old)
        else:
            fresh = self._keep_action_blocks(fresh, old)
        # ⚠ 2026-10-31 用户报「果园花圃界面一直刷新」的根因就在这里：`apply()` 是按
        # **区块种类序列**决定「就地改字」还是「整页重建」的，而 builder 里没有页首那个
        # 自动化开关块（它由 `inject_auto_switches` 事后插进去）。少了它，每 10 拍一次的
        # 重算（`COUNTDOWN_ACTIONS_EVERY`）都会让 kinds 对不上 → 整页 500+ 控件删了重建
        # （实测果园页 787ms 一次），眼睛看到的就是「一直在刷新」。
        # 所以热更新也要把开关块按原样补回（幂等：先清旧的后插到最前）。
        try:
            fresh = self.inject_auto_switches([fresh])[0]
        except Exception:  # noqa: BLE001 —— 补不回来就退回旧行为（重建一次，不至于崩）
            pass
        # 再兜一层：**倒计时永远只改字，不许重建整页**。区块结构对不上（数据刚好在
        # 这一步变了、某块消失/新增）就跳过这一拍，等下一次完整刷新去处理。
        if page_skeleton(fresh) != page_skeleton(old):
            return "skipped"
        # 倒计时这一拍**只改字**：`layout=False` 让渲染层比一遍 `sizeHint`，
        # 没变宽/变高就不重排（整页重排 30~50ms，而这里只是把「12:34」改成「12:33」）。
        result = view.apply(fresh, layout=False)
        for index, page in enumerate(self.pages):
            if page.get("id") == page_id:
                self.pages[index] = fresh
                break
        row = self._page_rows.get(page_id)
        if row is not None:
            text = self.nav_text(fresh)
            if self.nav.item(row).text() != text:
                self.nav.item(row).setText(text)
        return result

    @staticmethod
    def _keep_action_blocks(fresh: dict, old: dict) -> dict:
        """把上一份页面里的**非 builder 区块**（操作行、页尾说明）按原位置塞回新计划。

        `attach_actions` 会在页头/页尾加块，而它们要读库（`ops_rows`）—— 每秒都算一遍太浪费。
        这里按「首块对齐」推断头/尾长度：找到旧计划里第一个与 builder 首块同类的位置当
        头长度，其余超出 builder 长度的部分算尾。对不上就原样返回 fresh（kinds 变化 →
        只重建这一页，下一秒就稳了）。
        """
        old_blocks = list(old.get("blocks") or [])
        fresh_blocks = list(fresh.get("blocks") or [])
        if not old_blocks or not fresh_blocks:
            return fresh
        first_kind = fresh_blocks[0].get("kind")
        head = next((index for index, block in enumerate(old_blocks)
                     if block.get("kind") == first_kind), None)
        if head is None:
            return fresh
        tail_start = head + len(fresh_blocks)
        if tail_start > len(old_blocks):
            return fresh
        merged = old_blocks[:head] + fresh_blocks + old_blocks[tail_start:]
        fresh["blocks"] = merged
        return fresh

    # ---- 自动跑订单：同一个操作层路径，只是不用手点 ----
    def on_auto_orders_toggled(self, checked: bool) -> None:
        self.auto_orders = bool(checked)
        self._save_prefs(auto_orders=self.auto_orders)   # 落盘：下次启动保持（默认仍是关）
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动跑订单：数据一变就本地重算「可提交/待领奖/该删的单」"
            f"（一轮最多交 {order_mod.DEFAULT_MAX_ORDERS} 单，每单隔 "
            f"{order_mod.DEFAULT_DELAY:g} 秒；两轮之间隔 "
            f"{self.auto_order_interval_ms // 1000} 秒、"
            f"±{int(AUTO_ORDER_INTERVAL_SPREAD * 100)}% 抖动，"
            "不设每日发包上限（一直跑）；交单后满 10 秒才领奖）。"
            "⚠ 提交会真的扣仓库里的货。"
            if checked else
            "已关闭自动跑订单：只在订单页手动点按钮。")
        self.update_tick_label()

    def _build_orders(self, ctx) -> tuple[object, str, dict]:
        """订单这一轮该做什么（只读、不发包）。"""
        preview = actions_mod.build_preview(ctx, {"id": "order.auto", "params": {}})
        if not preview.sendable:
            # 没有可交 / 可删 / 待领奖的单，但每日奖励够了（10 / 20 单档）→ 单独去领，
            # 不必为了一个宝箱跑一整轮自动流程（2026-10-31）。
            box_preview = actions_mod.build_preview(ctx, {"id": "order.box", "params": {}})
            if box_preview.sendable and box_preview.requests:
                return box_preview, (f"{len(box_preview.requests)} 条请求："
                                     "领订单板每日奖励"), {}
            return None, "；".join(preview.problems[:2]) or "没有可跑的单", {}
        return preview, (f"{len(preview.requests)} 条请求："
                        + "、".join(entry["label"] for entry in preview.requests[:3])
                        + ("…" if len(preview.requests) > 3 else "")), {}

    def auto_order_preview(self):
        """该不该自动跑一轮订单 → `(preview 或 None, 原因)`（**绝不发包**）。"""
        if not self.auto_orders:
            return None, "自动跑订单：关"
        if self._acting or self._fetching:
            return None, "正在执行别的操作，先等它结束"
        ok, why = self.lanes.due("orders")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None or ctx.store is None:
            return None, "没有数据库上下文"
        try:
            preview, why, _info = self._build_orders(ctx)
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001
            return None, f"预演失败：{type(error).__name__}: {error}"
        return preview, why

    # ---- 自动喂养：空闲就喂，缺料才产（**一锅 3 份**），收产物只收到仓库上限 ----
    def on_auto_feed_toggled(self, checked: bool) -> None:
        self.auto_feed = bool(checked)
        self._save_prefs(auto_feed=self.auto_feed)      # 落盘：下次启动保持（默认仍是关）
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动喂养：每 2 秒本地判一次 —— 有产物待收先收（**只收到仓库上限**）→ "
            "空闲动物**直接喂**（一份饲料一只）→ 饲料不够才排产（**一锅 3 份**）；"
            f"发过请求的轮次才隔 {AUTO_FEED_INTERVAL_MS // 1000} 秒、"
            f"每天最多 {AUTO_FEED_MAX_PER_DAY} 个发包轮。⚠ 会真的花饲料和原料。"
            if checked else
            "已关闭自动喂养：只在养殖页手动点「自动喂养一轮」。")
        self.update_tick_label()

    def _build_feed(self, ctx) -> tuple[object, str, dict]:
        """养殖这一轮做什么（收产物 → 喂空闲 → 缺的排产）。只读、不发包。"""
        preview = actions_mod.build_preview(ctx, {"id": "animal.auto", "params": {}})
        if not preview.sendable:
            return None, "；".join(preview.problems[:2]) or "没有要喂的动物", {}
        plan = preview.targets if isinstance(preview.targets, dict) else {}
        bits = []
        if plan.get("harvest"):
            bits.append(f"收成品 {len(plan['harvest'])} 座")
        if plan.get("feeds"):
            bits.append(f"喂 {sum(p.count for p in plan['feeds'])} 只")
        if plan.get("produces"):
            total = sum(p.total for p in plan["produces"])
            bits.append(f"排产 {sum(p.batches for p in plan['produces'])} 锅（{total} 份）")
        return preview, " / ".join(bits) or f"{len(preview.requests)} 条请求", {}

    def auto_feed_preview(self):
        """该不该自动喂一轮 → `(preview 或 None, 原因)`（**绝不发包**）。"""
        if not self.auto_feed:
            return None, "自动喂养已关闭"
        if self._acting or self._fetching:
            return None, "正在执行别的操作，先等它结束"
        ok, why = self.lanes.due("feed")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None or ctx.store is None:
            return None, "没有数据库上下文"
        try:
            preview, why, _info = self._build_feed(ctx)
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001 —— 预演失败不该让心跳崩
            return None, f"预演失败：{type(error).__name__}: {error}"
        return preview, why

    # ---- 自动收工厂成品：完工即收（纯收益；货仓满就软退避、清完库存自动继续）----
    def on_auto_factory_toggled(self, checked: bool) -> None:
        self.auto_factory = bool(checked)
        self._save_prefs(auto_factory=self.auto_factory)   # 落盘：下次启动保持
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动收工厂：成品完工（按开工时刻+时长本地算到点）就自动收进仓库"
            f"（到点即收、不等轮次；发包后隔 {AUTO_FACTORY_INTERVAL_MS // 1000} 秒，"
            f"每天最多 {AUTO_FACTORY_MAX_PER_DAY} 个发包轮；货仓满时暂停并提示）。"
            if checked else
            "已关闭自动收工厂：只在工厂页手动点「收全部完工产品」。")
        self.update_tick_label()

    def on_auto_hive_toggled(self, checked: bool) -> None:
        """蜂箱自动收蜂糖的开关（默认开）。"""
        self.auto_hive = bool(checked)
        self._save_prefs(auto_hive=self.auto_hive)         # 落盘：下次启动保持
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            f"已开启自动收蜂糖：箱内攒满 {fter.HIVE_AUTO_MIN_HONEY} 蜜就自动收"
            f"（快照超过 {fter.HIVE_STALE_MS // 60000} 分钟不拿它下判断，"
            f"被拒后同数值 {fter.HIVE_REFUSE_BACKOFF_MS // 60000} 分钟内不再试）。"
            if checked else
            "已关闭自动收蜂糖：只显示箱内蜜量，不会自己发请求"
            "（手动按钮仍在果园花圃页「蜂箱」那一行）。")
        self.update_tick_label()

    def on_auto_fishery_toggled(self, checked: bool) -> None:
        """鱼饵垂钓自动一轮的开关（默认开）。"""
        self.auto_fishery = bool(checked)
        self._save_prefs(auto_fishery=self.auto_fishery)   # 落盘：下次启动保持
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动垂钓：周期一到就 收 → 钓 → 等 10 秒 → 收，诱饵不够顺手在鱼饵厂排产"
            f"（快照超过 {frh.limit_of('farm.fishery') // 60000} 分钟不拿它下判断）。"
            if checked else
            "已关闭自动垂钓：只显示周期与库存，不会自己发请求"
            "（手动按钮仍在鱼饵垂钓页「钓一次（选中）」）。")
        self.update_tick_label()

    def _build_hive(self, ctx) -> tuple[object, str, dict]:
        """蜂箱这一轮收哪些（只读、不发包）。判据与探针同一份（满箱口径）。

        没有 `next_due` 可给：蜂箱没有产出锚点字段（抓包里只有 `time` = 建箱时刻），
        算不出「下一箱什么时候满」，所以 `info` 只带当前蜜量。
        """
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.hive.auto", "params": {}})
        except SystemExit as exc:              # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), {}
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"蜂箱预演失败：{type(exc).__name__}: {exc}", {}
        # 数据太旧就别拿它决定收不收（2026-10-29 用户要求）：实测过一次本地显示 100 蜜、
        # 服务端回 20046 —— 就是「拿旧快照下判断」。先让自动刷新/手动刷新把数据换新。
        age_ms = (int(time.time() * 1000) - int(getattr(ctx, "base_ms", 0) or 0))
        if getattr(ctx, "base_ms", 0) and age_ms > fter.HIVE_STALE_MS:
            return None, (f"蜂箱数据是 {age_ms // 60000} 分钟前的（超过 "
                          f"{fter.HIVE_STALE_MS // 60000} 分钟）—— 不拿旧数决定收不收，"
                          "先刷新最新数据再判"), {}
        if not preview.sendable:
            return None, ("；".join(preview.problems[:2]) or "没有满箱的蜂箱"), {}
        ids = (preview.targets or {}).get("ids") if isinstance(preview.targets, dict) else []
        return preview, (f"{len(ids or [])} 只满箱 → {len(preview.requests)} 条请求"), {}

    def _build_fishery(self, ctx) -> tuple[object, str, dict]:
        """鱼饵垂钓这一轮要发什么（只读、不发包）。

        `next_due` 给**下一周期时刻**（`op_time + left_time`）—— 这是本地唯一算得出的
        「下一个动作到点」，通道靠它准时唤醒，不用每 2 秒白转。
        """
        next_due = 0
        try:
            st = ffi.state_of(getattr(ctx, "store", None))
            next_due = int(st.get("next_cycle_ms") or 0)
        except Exception:  # noqa: BLE001 —— 算不出就不给到点，走兜底复算
            next_due = 0
        info = {"next_due_ms": next_due}
        if getattr(ctx, "store", None) is None:
            return None, "没有可用数据库（--no-db）：读不到周期与库存", info
        limit = frh.limit_of("farm.fishery")
        base_ms = int(getattr(ctx, "base_ms", 0) or 0)
        age_ms = int(time.time() * 1000) - base_ms if base_ms else 0
        if base_ms and age_ms > limit:
            return None, (f"垂钓状态是 {age_ms // 60000} 分钟前的（超过 "
                          f"{limit // 60000} 分钟）—— 不拿旧周期决定钓不钓，先刷新"), info
        try:
            preview = actions_mod.build_preview(ctx, {"id": "farm.fishery.auto", "params": {}})
        except SystemExit as exc:            # 取不到凭证：这一轮算跳过，不算失败
            return None, str(exc).strip(), info
        except Exception as exc:  # noqa: BLE001 —— 预演炸了不该把线程带走
            return None, f"垂钓预演失败：{type(exc).__name__}: {exc}", info
        if not preview.sendable:
            return None, ("；".join(preview.problems[:2])
                          or "；".join(preview.notes[:2]) or "这一轮没有要做的事"), info
        steps = len((preview.targets or {}).get("plan", {}).get("steps") or [])
        return preview, (f"{steps} 步 → {len(preview.requests)} 条现在可签名的请求"), info

    def _build_factory(self, ctx) -> tuple[object, str, dict]:
        """工厂这一轮收哪些完工成品（只读、不发包）。"""
        # 「下一锅什么时候完工」——通道靠它算到点时刻（纯本地，不发包）。
        next_due = self._factory_next_due(ctx)
        preview = actions_mod.build_preview(ctx, {"id": "factory.harvest", "params": {}})
        if not preview.sendable:
            return None, "；".join(preview.problems[:2]) or "没有完工产品", {
                "next_due_ms": next_due}
        targets = preview.targets if isinstance(preview.targets, list) else []
        pots = sum(len(getattr(t, "ready", []) or []) for t in targets)
        return preview, (f"{len(targets)} 座工厂 / {pots} 锅完工 → "
                         f"{len(preview.requests)} 条请求"), {"next_due_ms": next_due}

    def _factory_next_due(self, ctx) -> int:
        """本地算「下一锅什么时候完工」→ 毫秒时刻（0 = 算不出）。只读库、不发包。"""
        try:
            factories = actions_mod.factory_rows(ctx)
        except Exception:  # noqa: BLE001 —— 算不出就不给到点，走兜底复算
            return 0
        now = int(time.time() * 1000)
        best = 0
        for factory in factories:
            for product in getattr(factory, "products", []) or []:
                left = factory_mod.product_left_ms(product, now_ms=now)
                if left is None or left <= 0:
                    continue
                at = now + int(left)
                best = min(best, at) if best else at
        return best

    def auto_factory_preview(self):
        """该不该自动收一轮工厂 → `(preview 或 None, 原因)`（**绝不发包**）。"""
        if not self.auto_factory:
            return None, "自动收工厂已关闭"
        if self._acting or self._fetching:
            return None, "正在执行别的操作，先等它结束"
        now = int(time.time() * 1000)
        # 货仓满的软冷却（60 秒）：不是错误、也别累计失败连击 —— 空间腾出来就继续
        if self._auto_factory_full_until > now:
            left = (self._auto_factory_full_until - now) / 1000
            return None, f"货仓满，{left:.0f} 秒后再试"
        ok, why = self.lanes.due("factory")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None or ctx.store is None:
            return None, "没有数据库上下文"
        try:
            preview, why, _info = self._build_factory(ctx)
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001 —— 预演失败不该让心跳崩
            return None, f"预演失败：{type(error).__name__}: {error}"
        if preview is None:
            if auto_mod.is_capacity_error(why):
                # 货仓满：软退避 60 秒、不累计失败连击（空间一腾出就该立刻继续）
                self._auto_factory_full_until = now + 60_000
                self._auto_factory_fail_code = auto_mod.CODE_WAREHOUSE_FULL
                # 顺便按节流取一次数据（清库存多半是在游戏里做的，本地库不会自己变）
                text = f"自动收工厂暂停：{why}"
                if text != getattr(self, "_factory_gate_text", ""):
                    self._factory_gate_text = text
                    self.lbl_message.setStyleSheet("color:#633806;")
                    self.lbl_message.setText(text + "；清了库存会自动继续"
                                              "（也可点右上角 ⟳ 获取最新数据）")
                if now - int(getattr(self, "_factory_probe_at", 0)) >= STALE_FETCH_MIN_MS:
                    self._factory_probe_at = now
                    self.refresh_now("货仓满、探一下空间腾出来没有")
            return None, why
        self._auto_factory_fail_code = ""
        return preview, why

    # ---- 库存监控：自动补货 / 自动出售（2026-10-17 新增的两条通道）----
    # 以前「逐物品策略」里的生产/出售开关**只影响手动按钮算不算任务**，没有任何调度入口，
    # 开了也不会自己动。现在各给一条通道：到点就问一句「库里有没有该补/该卖的」，
    # 有就跑、没有就安静跳过（跳过不算失败、不退避）。
    def _build_restock(self, ctx) -> tuple[object, str, dict]:
        """能生产就生产 → 排产/补种计划（只读、不发包；不看逐物品上下限）。

        **快照太旧时只排工厂、不补种**：地块是快照里的信息，几分钟前的空地在服务端
        可能早就种上了，照着旧库种下去只会换回 `20006 农场状态错误`
        （2026-10-18 实测：一轮 6 条 plant 全被拒）。工厂排产不受影响 ——
        它只带 factory_id + item_id，槽位由服务端校验。
        """
        age = actions_mod.snapshot_age_ms(ctx.store)
        allow_plant = age is None or age <= RESTOCK_PLANT_MAX_AGE_MS
        params = {"allow_plant": "1" if allow_plant else "0"}
        preview = actions_mod.build_preview(
            ctx, {"id": "warehouse.restock", "params": params})
        info = {"need_refresh": not allow_plant}
        if not preview.sendable:
            return None, "；".join(preview.problems[:2]) or "这轮排不出东西", info
        if allow_plant:
            why = f"{len(preview.requests)} 条请求（按耗时最短排产 / 补种缺的原料）"
        else:
            why = (f"快照已 {int(age // 60000)} 分钟旧：这轮只排工厂、不补种，"
                   f"顺手对齐一次数据（{len(preview.requests)} 条请求）")
        return preview, why, info

    def _build_sell(self, ctx) -> tuple[object, str, dict]:
        """高于上限且开了「自动出售」的物品 → 出售计划（只读、不发包）。"""
        preview = actions_mod.build_preview(ctx, {"id": "warehouse.sell", "params": {}})
        if not preview.sendable:
            return None, "；".join(preview.problems[:2]) or "没有超上限的物品", {}
        return preview, f"卖 {len(preview.requests)} 种超上限物品", {}

    def auto_restock_preview(self):
        """该不该自动补货 → `(preview 或 None, 原因)`（**绝不发包**，自检就测这个）。"""
        if not self.auto_restock:
            return None, "自动补货：关"
        if self._acting or self._fetching:
            return None, "正在执行别的操作，先等它结束"
        ok, why = self.lanes.due("restock")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None or ctx.store is None:
            return None, "没有数据库上下文"
        try:
            return self._build_restock(ctx)[:2]
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001
            return None, f"预演失败：{type(error).__name__}: {error}"

    def auto_sell_preview(self):
        """该不该自动出售 → `(preview 或 None, 原因)`（**绝不发包**，自检就测这个）。"""
        if not self.auto_sell:
            return None, "自动出售：关"
        if self._acting or self._fetching:
            return None, "正在执行别的操作，先等它结束"
        ok, why = self.lanes.due("sell")
        if not ok:
            return None, why
        ctx = self.action_ctx()
        if ctx is None or ctx.store is None:
            return None, "没有数据库上下文"
        try:
            return self._build_sell(ctx)[:2]
        except SystemExit as exc:
            return None, str(exc).strip()
        except Exception as error:  # noqa: BLE001
            return None, f"预演失败：{type(error).__name__}: {error}"

    def on_auto_restock_toggled(self, checked: bool) -> None:
        self.auto_restock = bool(checked)
        self._save_prefs(auto_restock=self.auto_restock)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动补货：约 "
            f"{lanes_mod.LANE_BY_KEY['restock'].interval_ms // 1000} 秒问一次"
            "「工厂还有空位吗、原料够吗」，有就按耗时最短排产/补种（不看逐物品设置）。"
            "⚠ 会花原料和金币。"
            if checked else
            "已关闭自动补货：只在仓库页手动点「能生产就生产」。")
        self.update_tick_label()

    def on_auto_sell_toggled(self, checked: bool) -> None:
        self.auto_sell = bool(checked)
        self._save_prefs(auto_sell=self.auto_sell)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启自动出售：约 "
            f"{lanes_mod.LANE_BY_KEY['sell'].interval_ms // 1000} 秒问一次"
            "「有没有高于上限且开了自动出售的物品」，有就卖掉（只卖到上限）。"
            if checked else
            "已关闭自动出售：只在仓库页手动点「按策略出售超上限」。")
        self.update_tick_label()

    def on_auto_checkin_toggled(self, checked: bool) -> None:
        self.auto_checkin = bool(checked)
        self._save_prefs(auto_checkin=self.auto_checkin)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启每日自动想你：每天第一次判定时发一条 daily/miss（走小程序链路），"
            "打完就停，今天不会再发；顺手把月历/纪念日读回来。"
            if checked else
            "已关闭每日自动想你：只在「每日想你」页手动点「今天想你」。")
        self.update_tick_label()

    def on_auto_nest_toggled(self, checked: bool) -> None:
        self.auto_nest = bool(checked)
        self._save_prefs(auto_nest=self.auto_nest)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启鸟巢自动刷新：每 30 分钟拉一次 nestlist，有存量的巢顺手收掉"
            "（collect 不花任何货币），收完页面就地更新。"
            if checked else
            "已关闭鸟巢自动刷新：只在「每日想你」页手动点「收鸟巢 / 查鸟巢」。")
        self.update_tick_label()

    def on_auto_market_toggled(self, checked: bool) -> None:
        self.auto_market = bool(checked)
        self._save_prefs(auto_market=self.auto_market)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启市场自动购买：到服务端给的刷新点后查一次货架，"
            "按名单逐格买（买完金币余额会低于下限的格子跳过；读不到余额就不买）。"
            if checked else
            "已关闭市场自动购买：只在「每日想你」页手动点「查市场」。")
        self.update_tick_label()

    def on_auto_npc_toggled(self, checked: bool) -> None:
        self.auto_npc = bool(checked)
        self._save_prefs(auto_npc=self.auto_npc)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启小动物订单：每 10 分钟读一次订单池，名单内的单完成（不花彩虹币）、"
            "名单外的单取消；只动已到场的小动物。"
            if checked else
            "已关闭小动物订单：只在「每日想你」页手动点「查订单」。")
        self.update_tick_label()

    def on_auto_train_toggled(self, checked: bool) -> None:
        self.auto_train = bool(checked)
        self._save_prefs(auto_train=self.auto_train)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启火车：每 10 分钟领奖、给未装满的车厢装箱、缺什么就排产"
            "（车厢需求临时顶掉物品上限；不花彩虹币）。"
            if checked else
            "已关闭火车：只在「每日想你」页手动点「跑一轮火车」。")
        self.update_tick_label()

    def on_auto_panda_toggled(self, checked: bool) -> None:
        self.auto_panda = bool(checked)
        self._save_prefs(auto_panda=self.auto_panda)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启熊猫侦探社：睡醒且没结果时按名单找物（免费），拿到报价就买数量最多那档；"
            "买完等它睡 2 小时（按服务端给的剩余时间算）。绝不自动雇佣。"
            if checked else
            "已关闭熊猫侦探社：只在「熊猫侦探社」页手动点「买数量最多那档」。")
        self.update_tick_label()

    def on_auto_secret_shop_toggled(self, checked: bool) -> None:
        self.auto_secret_shop = bool(checked)
        self._save_prefs(auto_secret_shop=self.auto_secret_shop)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启神秘商店：每天 20:00 刷新后按名单 + 扭蛋券保底自动兑换"
            "（已兑完 / 货币不够 / 低于保底的一律不换，rainbow_coin 恒 0）。"
            if checked else
            "已关闭神秘商店：只在「神秘商店」页手动兑换。")
        self.update_tick_label()

    def on_auto_giftbox_toggled(self, checked: bool) -> None:
        self.auto_giftbox = bool(checked)
        self._save_prefs(auto_giftbox=self.auto_giftbox)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启农场宝箱：场上有免费箱就开（要花彩虹币的一律不碰，连尝试都不发）。"
            if checked else
            "已关闭农场宝箱：只在宝箱卡片上手动开。")
        self.update_tick_label()

    def on_auto_ad_toggled(self, checked: bool) -> None:
        self.auto_ad = bool(checked)
        self._save_prefs(auto_ad=self.auto_ad)
        self.lbl_message.setStyleSheet("color:#185FA5;" if checked else "color:#888;")
        self.lbl_message.setText(
            "已开启广告奖励：有次数就领（随机奖励 / 体力），20150 立即停。"
            "⚠ 服务端不校验 play_id，次数与奖励仍会留痕。"
            if checked else
            "已关闭广告奖励：只在广告卡片上手动领。")
        self.update_tick_label()

    def on_due_changed(self, ready_count: int) -> None:
        """到点集合变了（有东西刚成熟/完工）→ 就地重画一次，界面立刻显示「可收」。"""
        if not ready_count:
            return
        if self._fetching or self._acting:
            return
        self._tick_count += 1
        self.load_source(self.current_target(), reason=f"本地计时：{ready_count} 件到点", auto=True)

    def on_tick_fetch(self, reason: str, *, force: bool = False) -> None:
        """（兼容旧调用点）事件驱动的采集请求 → 转给 `refresh_now()`。"""
        self.refresh_now(reason)

    def refresh_now(self, reason: str) -> None:
        """**唯一**的自动采集入口：操作失败 / 服务器与本机状态不匹配 → 立刻取一次。

        ★ 不做时间限定（2026-10-19 用户要求）：不判最小间隔、不看额度预算、
          不管安静时段、也不看「本地计时」这个展示开关。
          理由：这几条闸门是为「按时间采集」设计的；事件驱动的取数是**纠错**，
          被它们挡住只会让同一条错误一遍遍重撞，通道一起停摆。

        只保留三条与「时间节流」无关的安全底线：

        * 正在发包时不叠加（`_fetching`）；
        * 同一批事件在 `REFRESH_MERGE_MS` 内合并成一次（六条通道同时 20002 只发一发）；
        * 连续失败后按 `lover_pace.backoff_ms` 退避 —— 这是「别对着坏 token 猛敲」，
          不是配额节流；成功一次就清零。
        """
        if self._fetching:
            return
        now = int(time.time() * 1000)
        if now < int(getattr(self, "_quota_block_until", 0) or 0):
            # 硬配额用满：这段时间所有事件采集都不必再试（结果一定是被拒），
            # 到点由 `_retry_after_quota` 统一补一次。不写日志、不刷状态行。
            return
        gap = REFRESH_MERGE_MS
        streak = int(getattr(self, "_refresh_fail", 0) or 0)
        if streak:
            try:
                gap = max(gap, int(pace_mod.backoff_ms(streak, self.pace_policy)))
            except Exception:  # noqa: BLE001
                gap = max(gap, REFRESH_MERGE_MS)
        if now - int(getattr(self, "_refresh_at", 0) or 0) < gap:
            return
        self._refresh_at = now
        self.lbl_message.setStyleSheet("color:#185FA5;")
        self.lbl_message.setText(f"按事件取一次最新数据（{reason}）…")
        self.on_fetch(confirm=False, reason=reason,
                      pace_reason=pace_mod.REASON_SCRIPT, force=True)

    def on_tick_toggled(self, checked: bool) -> None:
        self.tick_sync = bool(checked)
        self._save_prefs(tick_sync=self.tick_sync)
        self._scheduler.set_enabled(self.tick_sync)
        if checked:
            self._scheduler.start()
            self.lbl_message.setStyleSheet("color:#185FA5;")
            self.lbl_message.setText("已开启本地计时：有东西到点就重新对齐一次（零发包）。"
                                     "⚠ 它**不管界面上的倒计时** —— 那些「还剩 X」"
                                     "每秒自己走（零发包、零读库）。")
        else:
            self._scheduler.stop()
            self.lbl_message.setStyleSheet("color:#888;")
            self.lbl_message.setText("已关闭本地计时：到点不再自动对齐（界面倒计时照走，"
                                     "自动化仍由各自的判定条件触发）。")

    def update_tick_label(self) -> None:
        """状态栏第二行：倒计时 + 采集节奏（让人一眼看出「多久没取」和「还能取几次」）。"""
        info = self._tick_info
        if not info:
            self.lbl_tick.setText("本地计时：未接入数据库（无法推算到期时刻）"
                                  if not appenv.DB_ENABLED else "本地计时：等待第一次心跳…")
            return
        bits: list[str] = []
        if info.get("total"):
            ready = info.get("ready", 0)
            bits.append(f"在计时 {info['total']} 件")
            if ready:
                bits.append(f"已到点 {ready} 件（等你去收）")
            if info.get("next_in_ms") is not None:
                bits.append(f"下一个：{info.get('next_label') or ''}"
                            f" 还有 {tick_mod.human_ms(info['next_in_ms'])}")
        else:
            bits.append("没有在计时的对象")
        if info.get("snapshot_age_ms") is not None:
            bits.append(f"快照龄 {tick_mod.human_ms(info['snapshot_age_ms'])}"
                        f"（{'新鲜' if info.get('snapshot_state') == 'fresh' else '偏旧'}）")
        pace = info.get("pace") or {}
        if pace:
            if pace.get("allowed"):
                bits.append(f"可采集（本小时 {pace.get('hour_used')}/{pace['policy']['max_per_hour']}、"
                            f"24h {pace.get('day_used')}/{pace['policy']['max_per_day']}）")
            elif pace.get("code") in (pace_mod.CODE_QUOTA_HOUR, pace_mod.CODE_QUOTA_DAY):
                reset = pace.get("quota_reset_ms")
                when = ""
                if reset and reset > info.get("now_ms", 0):
                    when = (f"，{tick_mod.human_ms(reset - info['now_ms'])}后恢复"
                            f"（约 {time.strftime('%H:%M', time.localtime(reset / 1000))}）")
                bits.append(f"暂不采集：本小时配额已用尽"
                            f"（{pace.get('hour_used')}/{pace['policy']['max_per_hour']}，"
                            f"24h {pace.get('day_used')}/{pace['policy']['max_per_day']}）{when}"
                            "—— 手点「获取最新数据」也不能越过，"
                            "但收获/喂养照常（不需要快照）")
            elif pace.get("code") == pace_mod.CODE_QUOTA_BUDGET:
                bits.append(f"额度预算还差 "
                            f"{max(1, int(pace.get('wait_ms', 0)) // 1000)} 秒"
                            f"（本小时 {pace.get('hour_used')}/{pace['policy']['max_per_hour']}）"
                            "—— 只影响「按时间自动取数」，而定时采集已停用；"
                            "操作失败/失步触发的对齐不受它限制")
            else:
                bits.append(f"暂不采集：还差 {int(pace.get('wait_ms', 0)) // 1000}s"
                            f"（{pace.get('code')}）")
        if self._tick_count:
            bits.append(f"计时重画 {self._tick_count} 次")
        if not self.tick_sync:
            bits.insert(0, "本地计时重画：关")
        # 自动收获：开关 + 今日轮次 + 上次结果（状态一眼可见）
        if not self.auto_harvest:
            bits.append("自动收获：关")
        else:
            store = None
            try:
                store = self.tick_store()
            except Exception:  # noqa: BLE001
                store = None
            if store is not None:
                try:
                    state = auto_mod.read_state(store)
                    today_rounds = (state.get("rounds") or 0) if state.get("day") == \
                        time.strftime("%Y-%m-%d") else 0
                    tail = f"自动收获：开（今日 {today_rounds} 轮"
                    if state.get("fail_streak"):
                        tail += f"，连续失败 {state['fail_streak']} 次"
                    if state.get("last_ok_ms"):
                        tail += f"，上次 {time.strftime('%H:%M', time.localtime(int(state['last_ok_ms']) / 1000))}"
                    bits.append(tail + "）")
                except Exception:  # noqa: BLE001
                    bits.append("自动收获：开")
            else:
                bits.append("自动收获：开")
        active = self.lanes.active()
        enabled = [spec.label for spec in lanes_mod.LANES if self.lane_enabled(spec.key)]
        bits.append(f"自动化通道：{len(enabled)} 条开"
                    + (f"（{active} 条正在跑）" if active else ""))
        if not self.auto_orders:
            bits.append("自动订单：关")
        if not self.auto_restock:
            bits.append("自动补货：关")
        if not self.auto_sell:
            bits.append("自动出售：关")
        self.lbl_tick.setText("⏱ " + " ｜ ".join(bits))

    # ---- 数据源 / 自动刷新 ----
    def current_target(self) -> str:
        """当前选中的数据源（下拉框为准，取不到就退回启动时的那个）。"""
        data = self.cmb_source.currentData()
        return str(data) if data else self._target

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True                  # 通道线程的收尾刷新别再碰已关的窗口
        for timer_name in ("_lane_timer", "_countdown_timer"):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                try:
                    timer.stop()
                except Exception:  # noqa: BLE001 —— 关窗时定时器可能已析构
                    pass
        if self._acting and self._action_worker is not None:
            answer = QMessageBox.question(
                self, "写操作还在执行",
                "操作还在后台执行（请求可能已经发出去了）。\n\n"
                "建议等它结束再退出 —— 退出会等最多 60 秒让回写跑完。现在等吗？",
                QMessageBox.Yes | QMessageBox.No)
            if answer == QMessageBox.Yes:
                self._action_worker.wait(60000)   # 等回写落库：半途退出容易留下「补账」尾巴
        # 通道线程也要等：每条最多 60 秒（它们各自在发包/回写，半途退出同样会留尾巴）
        for key, worker in list(getattr(self, "_lane_threads", {}).items()):
            try:
                worker.wait(60000)
            except Exception:  # noqa: BLE001
                pass
            self._lane_threads.pop(key, None)
        self._watcher.stop()
        scheduler = getattr(self, "_scheduler", None)
        if scheduler is not None:
            scheduler.stop()                  # 本地计时心跳也要停，免得退出后还在读库
        if self._action_ctx is not None:
            try:
                self._action_ctx.close()      # 操作层那条连接是窗口自己开的，走时关掉
            except Exception:  # noqa: BLE001
                pass
        # 正常关窗就把账号锁放掉：下次启动不必等「陈旧锁」判定，多开切换也更干脆
        if appenv.DASHBOARD_LOCK is not None:
            try:
                appenv.DASHBOARD_LOCK.release()
            except Exception:  # noqa: BLE001
                pass
            appenv.DASHBOARD_LOCK = None
        super().closeEvent(event)

    def update_watch_label(self) -> None:
        """状态栏第一行：自动刷新开关 + **数据到底有多旧**。

        「数据取自 HH:MM:SS（N 分钟前）」是 2026-10-20 加的：用户问「为什么状态刷新不及时」时
        第一件要能自己看出来的是**这份数据本身有多新** —— 界面再怎么重画，也不会比快照更新。
        """
        stamp = ""
        try:
            taken = report_time_ms(self.meta) or 0
            if taken:
                stamp = f"数据取自 {fmt_ts(taken)}（{fmt_dur(max(0, now_ms() - taken))}前）"
        except Exception:  # noqa: BLE001 —— 时间读不出来不该影响状态栏
            stamp = ""
        if not self.auto_refresh:
            self.lbl_watch.setText(
                (f"自动刷新：关 ｜ {stamp} —— 数据变了也不会自己上屏") if stamp
                else "自动刷新：关（勾上左边的开关即开）")
            return
        tail = f"｜已热更新 {self._reload_count} 次｜最后 {self._last_reload}" \
            if self._reload_count else "｜暂无变动"
        self.lbl_watch.setText(f"自动刷新：开（每 {self._watcher.interval_ms()} ms 查一次）{tail}"
                               + (f" ｜ {stamp}" if stamp else ""))

    def on_auto_refresh_toggled(self, checked: bool) -> None:
        self.auto_refresh = bool(checked)
        self._save_prefs(auto_refresh=self.auto_refresh)
        if checked:
            self._watcher.start()
            self.lbl_message.setStyleSheet("color:#185FA5;")
            self.lbl_message.setText("已开启自动刷新：数据一变就就地更新界面（不重建窗口）。")
        else:
            self._watcher.stop()
            self.lbl_message.setStyleSheet("color:#888;")
            self.lbl_message.setText("已关闭自动刷新；仍可用「重新加载」手动取最新数据。")
        self.update_watch_label()

    def on_data_changed(self, reason: str) -> None:
        """数据源变了（别的进程写了库/换了报文）—— 走热更新，不动窗口结构。

        **立刻刷**（不额外排队）：刷新本身已经是「只改变了的单元格」，
        再往后拖只会让画面比库慢半拍。抖动由 `_watcher` 自己的合并窗口负责。
        """
        if not self.auto_refresh or self._watcher._paused:
            return
        if self._fetching or self._acting:   # 正在发包/正在执行操作：等它回来自己刷，别抢
            self._watcher.mark_seen()
            return
        self.load_source(self.current_target(), reason=reason, auto=True)

    # ---- 写操作：操作台的按钮 → 预演 → 确认 → 后台执行 → 回写 → 热刷新 ----
    def on_confirm_toggled(self, checked: bool) -> None:
        self.confirm_actions = bool(checked)
        self._save_prefs(confirm_actions=self.confirm_actions)
        self.lbl_message.setStyleSheet("color:#888;")
        self.lbl_message.setText(
            "写操作发送前会弹预演确认。" if checked
            else "⚠ 已关闭确认弹窗：点按钮即发（前置校验仍然一定先跑，不过就一条都不发）。")

    def on_goto_ops(self) -> None:
        """跳到「农田」页 —— 操作按钮现在直接挂在各板块里（不再有独立操作台）。"""
        target = "fields" if "fields" in self._page_rows else next(
            (pid for pid in ("factories", "yards") if pid in self._page_rows), None)
        if target is None:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText("当前数据源是纯文件模式（--no-db），没有可操作的板块。")
            return
        self.goto_page(target)

    def action_ctx(self):
        """操作层上下文：懒建一条库连接，**每次用之前重读一遍地块行**。

        为什么要重读：界面上的数据可能来自几分钟前的快照，操作却要落在**现在**的库上。
        重读是一次本地 SQLite 查询（毫秒级、不发包），比拿着旧数据去写安全得多。
        """
        if not appenv.DB_ENABLED:
            return None
        try:
            if self._action_ctx is None:
                self._action_ctx = actions_mod.load_context(
                    self.db_path, timeout=self.fetch_timeout, use_proxy=self.use_proxy)
            else:
                actions_mod.refill(self._action_ctx)
        except SystemExit as exc:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(str(exc).strip())
            return None
        except Exception as exc:  # noqa: BLE001
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ 打不开数据库：{type(exc).__name__}: {exc}")
            return None
        return self._action_ctx

    def on_action(self, request: dict) -> None:
        """**所有操作按钮的唯一入口**：主线程里预演 → 确认 → 后台线程执行。

        页面上的自动化开关也走这里：`request == {"toggle": key, "checked": bool}`
        由 `_apply_toggle` 落到对应回调（改内存 + 立刻存盘），**不发包也不弹确认**。
        """
        toggle = (request or {}).get("toggle")
        if toggle:
            self._apply_toggle(str(toggle), bool((request or {}).get("checked")))
            return
        if self._acting:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText("上一个操作还在执行中，等它结束再点。")
            return
        payload = dict((request or {}).get("action") or {})
        if not payload.get("id"):
            return
        ctx = self.action_ctx()
        if ctx is None:
            return
        action = {"id": str(payload.get("id")), "params": dict(payload.get("params") or {})}
        try:
            preview = actions_mod.build_preview(ctx, action)
        except actions_mod.ActionError as exc:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ {exc}")
            return
        except SystemExit as exc:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(str(exc).strip())
            return
        except Exception as exc:  # noqa: BLE001
            log_error(f"preview({action.get('id')})", exc)
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ 预演失败：{type(exc).__name__}: {exc}"
                                     "（详见 data/errors.log）")
            return

        if not preview.sendable:
            if action["id"] in SILENT_LOCAL_ACTIONS:
                # 纯本地写的「没得做」（已在名单 / 本来就不在名单 / 没选中物品）：
                # 跟静默写同款待遇 —— 状态行报一句就完，**不弹框**。弹框的是
                # 「发不出去的服务器请求」，本地写没有「发」这个动作（2026-10-31）。
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText("⚠ " + (preview.problems[0]
                                                  if preview.problems else "没得做"))
                return
            lines = ["这条操作现在做不了（没有发出任何请求）：", ""]
            lines += [f"· {problem}" for problem in preview.problems]
            if preview.notes:
                lines += ["", "补充说明："] + [f"· {n}" for n in preview.notes]
            box = QMessageBox(self)
            box.setWindowTitle("前置校验未通过")
            box.setIcon(QMessageBox.Warning)
            box.setText(f"<b>{preview.title}</b>")
            box.setInformativeText("\n".join(lines))
            box.setStandardButtons(QMessageBox.Ok)
            box.exec()
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ {preview.title}：前置校验未通过（一条都没发）—— "
                                     f"{preview.problems[0] if preview.problems else ''}")
            return

        # 纯本地写（保存策略 / 规则 / 移出监控）：**不弹确认、不弹结果框**，
        # 直接写库 + 状态行报一句 —— 「改完还要点保存、还要点确认」正是用户要去掉的。
        # ⚠ 必须放在 `confirm_write` **之前**，否则开着「写操作确认」时还是会被拦一下。
        if (preview.local and not preview.requests
                and action["id"] in SILENT_LOCAL_ACTIONS):
            self.run_local_quiet(preview, ctx)
            return
        if self.confirm_actions and not self.confirm_write(preview):
            self.lbl_message.setStyleSheet("color:#888;")
            self.lbl_message.setText(f"已取消：{preview.title}（没有发出任何请求）。")
            return
        self.run_action(preview, ctx)

    def run_local_quiet(self, preview, ctx) -> None:
        """静默执行纯本地写（毫秒级）：不弹任何框，只更新状态行 + 就地热更新。"""
        if self._acting:                       # 正在发包：先攒着，发包结束再补
            self._pending_local.append((preview, ctx))
            return
        try:
            outcome = actions_mod.execute(preview, ctx)
        except Exception as exc:  # noqa: BLE001 —— 本地写失败也不能把窗口带走
            log_error(f"run_local_quiet({preview.action.get('id')})", exc)
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ 保存失败：{type(exc).__name__}: {exc}（详见 data/errors.log）")
            return
        if not outcome.ok:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText("⚠ " + (outcome.errors[0] if outcome.errors
                                             else outcome.summary()))
            return
        # ⚠ 必须 auto=False（强制全链路）：纯本地写只改 watch/json，**不动库**，
        # `auto=True` 的指纹短路会判定「数据没变」直接跳过整条重建链路 ——
        # 结果就是点了卡片、名单写进去了、卡片角标还停在旧状态（「未在名单」），
        # 再点一次反而弹「已经在名单里了」（2026-10-31 用户实拍）。
        try:
            self.load_source(self.current_target(), reason="配置已自动保存")
        except Exception:  # noqa: BLE001 —— 刷新失败不影响已经落库的结果
            pass
        # 成功提示放在刷新**之后**：load_source 全链路末尾的 update_header 会
        # 重设状态行，先写「✔」再刷新会被 header 文本盖掉（自检抓到过）。
        self.lbl_message.setStyleSheet("color:#27500A;")
        self.lbl_message.setText("✔ " + (outcome.lines[-1] if outcome.lines else "已保存"))

    def flush_pending_local(self) -> None:
        """把发包期间攒下的静默本地写补上（发包结束后调用）。"""
        pending, self._pending_local = list(self._pending_local), []
        for preview, ctx in pending:
            try:
                actions_mod.execute(preview, ctx)
            except Exception:  # noqa: BLE001
                continue
        if pending:
            # 攒着的写刚才才落盘：同 run_local_quiet，强制重建一次（auto=True
            # 的指纹短路看不到「只改了 watch 文件」这种变化）。
            try:
                self.load_source(self.current_target(), reason="配置已自动保存")
            except Exception:  # noqa: BLE001
                pass

    def run_retention_sweep(self) -> None:
        """每小时的数据目录滚动回收：**每个账号**都按策略清一遍（含离线的）。

        没有要删的就完全静默；清了东西才在状态行报一句（绿色，不打断任何操作）。
        """
        try:
            import data_retention as retention_mod
            lines = retention_mod.cleanup_all_accounts(accounts_mod.ACCOUNTS_DIR)
        except Exception:  # noqa: BLE001 —— 回收失败不影响看板
            return
        # 顺手清一次 SQLite 台账（`mutation` 历史行）：文件回收管不到库里的行。
        # `maybe_purge` 自带 6 小时闸，这里每拍调也只是一次 meta 读。
        try:
            import lover_pending as _pending_mod
            _store = self.tick_store()
            if _store is not None:
                _removed = int(_pending_mod.maybe_purge(_store))
                if _removed:
                    lines.append(f"[{paths.ACTIVE_ACCOUNT}] 台账清 {_removed} 行")
        except Exception:  # noqa: BLE001 —— 清不动不能影响回收
            pass
        # 库内流水（`op_log` 索引 / 台账）+ 回收磁盘：**放后台线程**。
        # VACUUM 要把上百 MB 的库重写一遍（几秒），绝不能在 UI 线程上做。
        started = self._start_db_maintenance()
        if started and lines:
            lines.append("库内流水清理已在后台进行")
        if not lines:
            return
        try:
            self.lbl_message.setStyleSheet("color:#27500A;")
            self.lbl_message.setText("🧹 " + "；".join(lines))
        except RuntimeError:  # noqa: BLE001 —— 关窗竞态下 label 可能已销毁
            pass

    # ---- 库内流水维护（后台线程）----
    def _start_db_maintenance(self) -> bool:
        """给**所有账号**的库清过期流水 + 必要时 VACUUM → 是否真的起了线程。

        闸门在 meta（`db.maintained_ms`，12 小时一次）；VACUUM 另有「空闲页 ≥8MB 且
        距上次 ≥3 天」的条件（见 `lover_db.maintenance`），所以大多数时候只是几条 DELETE。
        """
        if getattr(self, "_db_maint_running", False):
            return False
        try:
            import lover_db as _db
            store = self.tick_store()
            if store is None:
                return False
            last = int(store.get_meta("db.maintained_ms") or 0)
            if int(time.time() * 1000) - last < 12 * 3600_000:
                return False
            store.set_meta("db.maintained_ms", str(int(time.time() * 1000)))
        except Exception:  # noqa: BLE001 —— 拿不到库就别清
            return False
        self._db_maint_running = True

        def _work() -> None:
            try:
                import lover_db as _db
                for account in sorted(accounts_mod.ACCOUNTS_DIR.iterdir()):
                    if not account.is_dir():
                        continue
                    db_path = account / "lover.sqlite3"
                    if not db_path.exists():
                        continue
                    try:
                        _db.maintenance(db_path)
                    except Exception:  # noqa: BLE001 —— 一个号失败不影响别的号
                        continue
            finally:
                self._db_maint_running = False

        try:
            threading.Thread(target=_work, name="db-maintenance", daemon=True).start()
            return True
        except Exception:  # noqa: BLE001
            self._db_maint_running = False
            return False

    def confirm_write(self, preview) -> bool:
        """写操作确认框：预演 + 前置校验 + 请求原文，默认按钮是「发送」。"""
        box = QMessageBox(self)
        box.setWindowTitle("确认写操作")
        box.setIcon(QMessageBox.Question)
        box.setText(f"<b>{preview.title}</b><br>"
                    f"要向服务器发 <b>{len(preview.requests)} 条请求</b>"
                    f"（逐条新 ts / 新签名，失败即停、不重试）吗？")
        info = list(preview.lines)
        if preview.notes:
            info += [""] + [f"· {n}" for n in preview.notes]
        info += ["", "预期效果："] + [f"· {line}" for line in preview.expected]
        info += ["", "确认后每条请求会在发送前**当场重取新 ts、重算签名**，"
                     "其余参数与下面展示的逐字相同。"]
        box.setInformativeText("\n".join(info))
        box.setDetailedText("请求原文（access_token 已打码）\n\n" + preview.request_text()
                            + f"\n\n数据来源：{preview.origin}")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Yes)
        box.button(QMessageBox.Yes).setText("发送")
        box.button(QMessageBox.Cancel).setText("取消")
        return box.exec() == QMessageBox.Yes

    def run_action(self, preview, ctx) -> None:
        self._acting = True
        self._action_lines = []
        self._action_buttons_state = self._freeze_action_buttons()
        self.btn_fetch.setEnabled(False)
        self.lbl_message.setStyleSheet("color:#185FA5;")
        self.lbl_message.setText(f"正在执行：{preview.title} …（单发/逐条，不重试）")
        worker = ActionWorker(preview, ctx, timeout=self.fetch_timeout, parent=self)
        worker.progress.connect(self.on_action_progress)
        worker.succeeded.connect(self.on_action_ok)
        worker.failed.connect(self.on_action_fail)
        worker.finished.connect(self.on_action_done)
        self._action_worker = worker
        worker.start()

    def _freeze_action_buttons(self) -> dict:
        """执行期间把操作按钮全冻住（记住各自的启用态，结束后按原样还回去）。"""
        state: dict = {}
        for hub in self.findChildren(ActionHub):
            holder = hub.parent()
            if holder is None:
                continue
            for button in holder.findChildren(QPushButton):
                state[button] = button.isEnabled()
                button.setEnabled(False)
        return state

    def _thaw_action_buttons(self) -> None:
        for button, enabled in getattr(self, "_action_buttons_state", {}).items():
            try:
                button.setEnabled(bool(enabled))
            except RuntimeError:      # 控件已被热更新换掉（C++ 对象已删）
                continue
        self._action_buttons_state = {}

    def on_action_progress(self, text: str) -> None:
        self._action_lines.append(text)
        tail = text.strip().splitlines()[-1] if text.strip() else ""
        self.lbl_message.setStyleSheet("color:#185FA5;")
        self.lbl_message.setText(f"正在执行… {tail[:160]}")

    def on_action_ok(self, outcome) -> None:
        self._action_lines += list(outcome.lines)
        if self._auto_kind == "harvest":
            # 自动收获：**不弹模态框**（否则每熟一次被打断），只更新状态行 + 就地热更新
            self._mark_auto_result(outcome.ok, outcome)
            self.load_source(self.current_target(), reason="自动收获完成")
            return
        if self._auto_kind == "feed":
            # 自动喂养：不弹框；**不动自动收获的状态/冷却**（三个自动化各记各的）
            color = "#27500A" if outcome.ok else "#633806"
            self.lbl_message.setStyleSheet(f"color:{color};")
            self.lbl_message.setText(
                ("✔ 自动喂养完成：" if outcome.ok else "⚠ 自动喂养没全成：") + outcome.summary())
            self.load_source(self.current_target(), reason="自动喂养完成")
            return
        if self._auto_kind == "factory":
            # 自动收工厂：不弹框；**不碰农田自动收获的连击/冷却**（各记各的）
            color = "#27500A" if outcome.ok else "#633806"
            self.lbl_message.setStyleSheet(f"color:{color};")
            self.lbl_message.setText(
                ("✔ 自动收工厂完成：" if outcome.ok else "⚠ 自动收工厂没全成：")
                + outcome.summary())
            if not outcome.ok:
                text = "；".join(str(x) for x in (outcome.errors or []))
                if auto_mod.is_capacity_error(text):
                    self._auto_factory_full_until = int(time.time() * 1000) + 60_000
                    self._auto_factory_fail_code = auto_mod.CODE_WAREHOUSE_FULL
            self.load_source(self.current_target(), reason="自动收工厂完成")
            return
        if self._auto_kind == "order":
            # 自动跑订单：同样不弹框；**不写自动收获的状态**（两个自动化各记各的）
            if outcome.ok:
                self.lbl_message.setStyleSheet("color:#27500A;")
                self.lbl_message.setText(f"✔ 自动订单：{outcome.summary()}")
            else:
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText(f"⚠ 自动订单未全部成功：{outcome.summary()}")
            self.load_source(self.current_target(), reason="自动订单完成")
            return
        detail = "\n".join(outcome.lines) or "（没有更多细节）"
        if outcome.paths:
            detail += "\n\n落盘报文：\n" + "\n".join(str(Path(p).name) for p in outcome.paths)
        if outcome.aborted:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ 已中止：{'；'.join(outcome.errors[:2])}")
        elif outcome.ok:
            self.lbl_message.setStyleSheet("color:#27500A;")
            self.lbl_message.setText(f"✔ {outcome.action.get('id')} 完成：{outcome.summary()}")
        else:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"⚠ {outcome.summary()}")
        box = QMessageBox(self)
        box.setWindowTitle("操作结果")
        box.setIcon(QMessageBox.Information if outcome.ok else QMessageBox.Warning)
        box.setText(f"<b>{outcome.summary()}</b>")
        box.setInformativeText(
            "地块状态、仓库、金币/经验都已按响应回写数据库；看板马上热更新。"
            if outcome.ok else
            "服务端可能已经受理了一部分 —— 上面的逐条结果看仔细；"
            "落盘响应可以在这页用「补账」再入一次（幂等键去重）。")
        box.setDetailedText(detail)
        box.exec()
        # 回写已经落库：立刻重读一遍（不重建窗口，只就地刷新）
        self.load_source(self.current_target(), reason=f"操作完成（{outcome.action.get('id')}）")

    def on_action_fail(self, message: str) -> None:
        if self._auto_kind == "harvest":
            # 自动收获失败：不弹框（状态行里已写明失败次数与冷却时刻），等下一轮
            self._mark_auto_result(False, None, message)
            return
        if self._auto_kind == "feed":
            # 自动喂养失败：不弹框、不碰自动收获的冷却；下一轮（90 秒后）自己重试
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"⚠ 自动喂养失败：{message}")
            return
        if self._auto_kind == "factory":
            # 自动收工厂失败：不弹框、不碰其它自动化的冷却；容量类错误只软歇 60 秒
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"⚠ 自动收工厂失败：{message}")
            if auto_mod.is_capacity_error(message):
                self._auto_factory_full_until = int(time.time() * 1000) + 60_000
                self._auto_factory_fail_code = auto_mod.CODE_WAREHOUSE_FULL
            return
        if self._auto_kind == "order":
            # 自动订单失败：不弹框、**不碰自动收获的冷却**（否则收获会被订单连累停 30 分钟）
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"⚠ 自动订单失败：{message}")
            return
        self.lbl_message.setStyleSheet("color:#A32D2D;")
        self.lbl_message.setText(f"✗ 操作失败：{message} —— 没有重试，也没有回写数据库。")
        # 操作失败 → **立刻取一次最新数据**（这是自动采集的两条触发条件之一）。
        # 失败多半意味着本地与服务端对不上（位置/槽位/库存已变），先对齐再让人决定要不要重试。
        self.refresh_now("操作失败，先对齐一次")
        box = QMessageBox(self)
        box.setWindowTitle("操作失败")
        box.setIcon(QMessageBox.Critical)
        box.setText("操作执行失败（没有重试、没有回写数据库）")
        box.setInformativeText(message)
        box.setDetailedText("\n".join(self._action_lines) or "（没有更多细节）")
        box.exec()

    def _mark_auto_result(self, ok: bool, outcome=None, error: str = "") -> None:
        """自动收获这一轮的结果落库（成功清连击、失败进冷却），并刷新状态栏文案。"""
        store = self.tick_store()
        if store is None:
            return
        if not ok and not error and outcome is not None:
            # 逐条失败（例如某条被服务端 20007 拒）不会抛异常，错误只在 outcome.errors 里
            error = "；".join(str(x) for x in (getattr(outcome, "errors", None) or []))[:200]
        fields = 0
        if outcome is not None:
            try:
                fields = sum(len(getattr(report, "fields", []) or [])
                             for report in (getattr(outcome, "reports", None) or []))
            except Exception:  # noqa: BLE001
                fields = 0
        try:
            state = auto_mod.mark_run(store, ok=ok, fields=fields,
                                      code=("" if ok else
                                            (auto_mod.CODE_WAREHOUSE_FULL
                                             if auto_mod.is_capacity_error(error) else "")),
                                      policy=self.auto_policy,
                                      note=("看板自动收获" if ok
                                            else (error or "看板自动收获失败")[:200]))
        except Exception:  # noqa: BLE001
            return
        if ok:
            self._full_probes = 0              # 收成功了 → 满仓探测的退避也归零
            self._full_gate_text = ""
            self.lbl_message.setStyleSheet("color:#27500A;")
            self.lbl_message.setText(f"✔ 自动收获完成：{outcome.summary() if outcome else '已受理'}"
                                     f" ｜ 今天第 {state.get('rounds', 0)} 轮")
        elif auto_mod.is_capacity_error(error):
            # 仓库满：只软退避 1 分钟、不累计失败连击；空间一腾出来（gate 里会复核）
            # 就立刻继续 —— 不再让一次满仓把自动化按在地上等 10 分钟。
            wait = int(getattr(self.auto_policy, "fail_soft_ms", 60_000)) // 1000
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(
                f"⚠ 自动收获暂停：仓库放不下（{str(error)[:80]}）—— {wait} 秒后自动重试；"
                "清了库存就会自己继续（游戏里清的，点右上角「⟳ 获取最新数据」立刻恢复）")
        else:
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(
                f"⚠ 自动收获失败（已记失败 {state.get('fail_streak', 0)} 次，"
                f"冷却到 {time.strftime('%H:%M:%S', time.localtime(int(state.get('cooldown_until') or 0) / 1000))}）"
                + (f"：{error}" if error else ""))

    def on_action_done(self) -> None:
        self._acting = False
        self._auto_kind = ""
        self.btn_fetch.setEnabled(True)
        self._thaw_action_buttons()
        self.flush_pending_local()      # 发包期间改的配置，现在补写（静默）

    # ---- 填充 ----
    @staticmethod
    def nav_text(item: dict) -> str:
        return f"{item['title']}   {item['badge']}"

    def fill(self, pages: list[dict], meta: dict, *, keep_page: str = "") -> None:
        """**结构性重建**（只在页集合变化时走这条路）：换掉导航与页面控件。

        日常的数据刷新**不走这里** —— 走 `apply_pages()` 的热更新，页面控件原地打补丁。
        """
        keep = keep_page or self.current_page_id()
        pages = self.inject_auto_switches(list(pages))
        # 默认页：`DEFAULT_PAGE` 在就开它，否则退回第一页（总览已挪到最后，不能再用 pages[0]）
        ids = [item["id"] for item in pages]
        first = (DEFAULT_PAGE if DEFAULT_PAGE in ids
                 else (ids[0] if ids else ""))
        target = keep if keep in ids else first
        while self.stack.count():
            widget = self.stack.widget(0)
            self.stack.removeWidget(widget)
            widget.deleteLater()
        self.nav.blockSignals(True)
        self.nav.clear()
        self._views = {}
        self._page_rows = {}
        self._row_pages = {}
        group = None
        for item in pages:
            if item["group"] != group:
                group = item["group"]
                header = QListWidgetItem(f"— {group} —")
                header.setFlags(Qt.NoItemFlags)
                header.setForeground(Qt.gray)
                self.nav.addItem(header)
            entry = QListWidgetItem(self.nav_text(item))
            # 悬停看全名（导航被拖窄、或角标特别长时靠这个补齐信息）
            entry.setToolTip(f"{item['title']}（{item['id']}） ｜ {item['badge']}")
            self.nav.addItem(entry)
            # ⚠ 2026-11-26：**只建当前这一页的控件**，其余页先懒着（切过去再建）。
            # 冷启动与「页集合变化」都要重建全部页面，实测 18 页 128 个区块 ≈ 10.7 秒；
            # 用户打开时只看得到一页，其余纯属白建。
            view = PageView(item, lazy=(item["id"] != target))
            view.action_requested.connect(self.on_action)     # 操作台的按钮 → 统一执行入口
            self.stack.addWidget(view)
            self._views[item["id"]] = view
            self._page_rows[item["id"]] = self.nav.count() - 1
            self._row_pages[self.nav.count() - 1] = item["id"]
        self.nav.blockSignals(False)
        self.pages = pages
        self.meta = meta
        self.goto_page(target)
        self.fit_nav_width()
        self.update_header(meta, pages)

    # ---- 左侧导航宽度：可拖动 + 记住 ----

    def nav_text_width(self) -> int:
        """最长一行要占多少像素（分组标题也算：`— 经营 —` 不算宽，但页名 + 角标算）。"""
        metrics = self.nav.fontMetrics()
        longest = 0
        for row in range(self.nav.count()):
            text = self.nav.item(row).text()
            if text:
                longest = max(longest, metrics.horizontalAdvance(text))
        return longest

    def fit_nav_width(self) -> None:
        """给导航一个**够用**的宽度。

        * 用户拖过（`nav_width > 0`）→ 尊重那个宽度，不擅自改；
        * 从没拖过（`nav_width == 0`）→ 按最长一行自适应（封顶 `NAV_AUTO_MAX_WIDTH`）。
        """
        width = self.nav_width or min(NAV_AUTO_MAX_WIDTH,
                                      max(NAV_MIN_WIDTH, self.nav_text_width() + NAV_PAD_WIDTH))
        sizes = self.nav_splitter.sizes()
        total = sum(sizes)
        if total <= width:
            total = max(width + 320, 900)       # 还没布局（sizes 全 0）：给个合理初始值
        self.nav_splitter.setSizes([width, max(1, total - width)])

    def on_nav_splitter_moved(self, pos: int, index: int) -> None:
        """拖动分隔条 → 记下新宽度（防抖落盘，别每像素写一次）。"""
        if index != 0:
            return
        width = max(NAV_MIN_WIDTH, min(NAV_MAX_WIDTH, int(self.nav.width())))
        if width == self.nav_width:
            return
        self.nav_width = width
        if not self._persist_prefs:
            return                          # 自检窗口绝不写真机偏好
        if self._nav_save_timer is None:
            self._nav_save_timer = QTimer(self)
            self._nav_save_timer.setSingleShot(True)
            self._nav_save_timer.setInterval(NAV_SAVE_DELAY_MS)
            self._nav_save_timer.timeout.connect(self.save_nav_width)
        self._nav_save_timer.start()

    def save_nav_width(self) -> None:
        """把导航宽度写进偏好（`nav_width=0` 表示自适应）。"""
        if not self._persist_prefs:
            return
        try:
            ui_prefs.save({"nav_width": int(self.nav_width)}, self._prefs_path)
        except Exception:  # noqa: BLE001 —— 记不住宽度不该影响界面
            pass

    def goto_page(self, page_id: str) -> None:
        row = self._page_rows.get(page_id)
        if row is None:
            return
        view = self._views.get(page_id)
        if view is not None:
            self.paint_page(page_id)              # 懒加载的页：切过去时才建控件
            self.stack.setCurrentWidget(view)
        self.nav.setCurrentRow(row)

    def paint_page(self, page_id: str) -> str:
        """确保这一页的控件是**最新的**（懒加载页在这里才真正建出来）。

        返回 `unchanged/patched/rebuilt`；页面没建过就是 `rebuilt`。
        """
        view = self._views.get(page_id)
        if view is None:
            return "skipped"
        try:
            return str(view.materialize())
        except Exception:  # noqa: BLE001 —— 一页画崩了不该让导航失灵
            return "skipped"

    def current_page_id(self) -> str:
        index = self.stack.currentIndex()
        for page_id, view in self._views.items():
            if self.stack.indexOf(view) == index:
                return page_id
        return ""

    def apply_pages(self, pages: list[dict], meta: dict) -> dict:
        """**热更新入口**：页集合没变就只改内容，**一个控件都不重建**。

        返回 `{unchanged, patched, rebuilt, structure}` 计数（给状态行显示用）。
        """
        ids = [item["id"] for item in pages]
        if list(self._views) != ids:      # 页集合变了（极少见）→ 只能结构性重建
            self.fill(pages, meta, keep_page=self.current_page_id())
            return {"unchanged": 0, "patched": 0, "rebuilt": 0, "structure": 1,
                    "deferred": 0}
        stats = {"unchanged": 0, "patched": 0, "rebuilt": 0, "structure": 0,
                 "deferred": 0}
        _changed: list[str] = []
        # ⚠ 2026-11-26：**只重画当前可见页**，其余页只把内容记下来（`defer`），
        # 等用户切过去时再建/再打补丁（`paint_page`）。
        # 实测：一次结构变化的全量刷新要重建 128 个区块、`addWidget` 4550 次 ≈ 10.7 秒，
        # 绝大多数是没人看的页。现在这一条把「切页」的代价挪到真正的切页动作上。
        visible = self.current_page_id()
        for item in pages:
            page_id = item["id"]
            if page_id == visible:
                _r = self._views[page_id].apply(item)
            else:
                _r = self._views[page_id].defer(item)
            if _r not in ("unchanged", "deferred"):
                _changed.append(f"{page_id}:{_r}")
            stats[_r] = stats.get(_r, 0) + 1
            row = self._page_rows.get(page_id)
            if row is not None:
                text = self.nav_text(item)
                if self.nav.item(row).text() != text:
                    self.nav.item(row).setText(text)
        self.pages = pages
        self.meta = meta
        self.refresh_targets()      # 下拉文案（快照号/时间）跟着更新，但不换选中项
        stats["changed"] = _changed
        return stats

    def update_header(self, meta: dict, pages: list[dict], *,
                      stats: dict | None = None, reason: str = "", auto: bool = False) -> None:
        """顶部账号摘要 + 数据来源说明（热更新时把「改了几页」如实报出来）。"""
        account = account_of(self._last_doc) if hasattr(self, "_last_doc") else {}
        if account:
            self.lbl_account.setText(
                f"{s(account.get('farm_name'))} ｜ Lv{s(account.get('level'))} ｜ "
                f"金币 {s(account.get('gold_coin'))} ｜ {s(account.get('my_id'))}")
        if meta.get("from_db"):
            origin = (f"本地数据库 · 快照#{meta.get('snapshot_id')} · {meta.get('taken_at')}"
                      f"（源 {Path(str(meta.get('source') or '')).name or '—'}）")
        else:
            origin = f"抓包文件 {meta.get('name', '')} ｜ {meta.get('status') or '纯 JSON'}"
        if auto:
            touched = sum(stats.get(key, 0) for key in ("patched", "rebuilt", "structure")) if stats else 0
            deferred = int(stats.get("deferred", 0)) if stats else 0
            self.lbl_message.setStyleSheet("color:#27500A;" if touched else "color:#888;")
            self.lbl_message.setText(
                f"✔ {reason}：已就地更新界面"
                f"（{touched} 页有变化、{stats.get('unchanged', 0) if stats else 0} 页无变化"
                + (f"、{deferred} 页未打开（切过去再建）" if deferred else "")
                + f"，未重建窗口）｜来自 {origin}")
        else:
            self.lbl_message.setStyleSheet("color:#185FA5;")
            self.lbl_message.setText(
                f"来自 {origin} ｜ {len(pages)} 个页面 ｜ "
                + ("数据一变就自动就地刷新" if self.auto_refresh else "点「重新加载」可手动刷新"))

    def on_nav_changed(self, row: int) -> None:
        if row < 0 or row >= self.nav.count():
            return
        if not (self.nav.item(row).flags() & Qt.ItemIsSelectable):
            return
        page_id = self._row_pages.get(row)
        view = self._views.get(page_id) if page_id else None
        if view is not None:
            if page_id:
                self.paint_page(page_id)          # 懒加载的页：切过去时才建控件
            self.stack.setCurrentWidget(view)

    def on_source_changed(self, index: int) -> None:
        self.load_source(str(self.cmb_source.itemData(index)))

    def on_reload(self) -> None:
        """重新加载当前数据源（数据库的话就是重读当前快照）。"""
        self.load_source(str(self.cmb_source.currentData() or self._target))

    def on_open(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择抓包响应文件", str(PROJECT_ROOT),
            "响应报文 (*.txt *.json);;所有文件 (*)")
        if path:
            self.load_source(path)

    def load_source(self, target: str | Path, *, reason: str = "",
                    auto: bool = False) -> dict | None:
        """读数据 → 规划页面 → **热更新**到界面上（数据没变就什么都不做）。

        返回 `apply_pages` 的统计（`patched/unchanged/rebuilt`），失败时 `None` ——
        调用方（通道刷新）据此判断「这次到底改了几个控件」，别只写一句「重建页面」。
        """
        # 同一个数据指纹 → 直接跳过整条链路：读库（~50ms）+ 规划 15 页（~50ms）+
        # 刷新控件（~20ms）。watcher 只看「文件变没变」，而写日志/写 WAL 也算变，
        # 以前这类「其实没新数据」的唤醒也会白刷一次（2026-10-19 卡顿排查）。
        if auto:
            sig = self.source_signature()
            if getattr(self, "_load_sig", "") and sig == self._load_sig:
                watcher = getattr(self, "_watcher", None)
                if watcher is not None:
                    watcher.mark_seen()
                return {"unchanged": len(self.pages), "patched": 0,
                        "rebuilt": 0, "structure": 0}
        try:
            doc, meta = load_target(target, self.db_path)
        except SystemExit as exc:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(str(exc))
            return
        self._target = str(target)
        self.select_source(str(target))
        cat = catalog_mod.get_catalog()
        self._last_doc = doc
        # 操作台的按钮/下拉必须基于**库里的最新状态**：这里重读一遍地块行再规划
        ctx = self._action_ctx
        if ctx is not None:
            try:
                actions_mod.refill(ctx)
            except SystemExit as exc:
                ctx = None
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText(f"操作台暂不可用：{exc}")
        # P1：建页前先把「通道运行态 + 每页待办」塞进 meta（页面侧零改动就能用）
        meta = self.automation_meta(meta)
        pages = build_pages(doc, cat, meta, ctx=ctx)
        self.inject_auto_switches(pages)      # 自动收获 → 农田页、自动跑订单 → 订单页
        stats = self.apply_pages(pages, meta)
        self.update_header(meta, pages, stats=stats, reason=reason, auto=auto)
        if auto:
            self._reload_count += 1
            self._last_reload = time.strftime("%H:%M:%S")
            self.update_watch_label()
        # 刚自己重读过一遍：把指纹记为基线，免得下一轮又白刷一次
        try:
            self._load_sig = self.source_signature()
        except Exception:  # noqa: BLE001
            self._load_sig = ""
        watcher = getattr(self, "_watcher", None)
        if watcher is not None:
            watcher.mark_seen()
        return stats


    # ---- 账号 ----
    def on_accounts(self) -> None:
        """账号列表：切换 / 粘 token 建号 / 移出列表（都不动别人的库）。"""
        # 比的是**这个进程正在用的号**（可能是 `--account` 指定的多开窗口），
        # 不是账号表里的 active —— 否则在多开窗口里切号会静悄悄不重启。
        before = paths.ACTIVE_ACCOUNT
        dialog = AccountDialog(self)
        dialog.exec()
        self.refresh_credentials()
        self.refresh_targets()
        if dialog.switched and accounts_mod.active_id() not in ("", before):
            self.ask_restart_for_account()

    def ask_restart_for_account(self) -> None:
        record = accounts_mod.active() or {}
        name = record.get("name") or record.get("id") or ""
        answer = QMessageBox.question(
            self, "切换账号",
            f"当前账号已切到：{name}\n\n"
            "数据库、报文目录、凭证都要换到新账号下 —— 需要重启看板才会生效。\n"
            "现在重启吗？（重启后如果新号还没数据，点「⟳ 获取最新数据」建库）")
        if answer == QMessageBox.Yes:
            self.restart_app()

    def restart_app(self) -> None:
        """重启自己：**先放掉单实例锁**，否则新进程会被「看板已经在跑」挡在门外。"""

        from PySide6.QtCore import QProcess

        if appenv.DASHBOARD_LOCK is not None:
            try:
                appenv.DASHBOARD_LOCK.release()
            except Exception:  # noqa: BLE001
                pass
            appenv.DASHBOARD_LOCK = None

        script = Path(sys.argv[0]).resolve()
        # 重启后要跟随**新选中的账号**：把 `--account`（多开覆盖）摘掉，
        # 否则新进程还会被钉在旧号上，用户看到的还是切之前的库。
        rest: list[str] = []
        skip_next = False
        for arg in sys.argv[1:]:
            if skip_next:
                skip_next = False
                continue
            if str(arg) == "--account":
                skip_next = True
                continue
            rest.append(str(arg))
        try:
            if getattr(sys, "frozen", False):
                QProcess.startDetached(sys.executable, rest, str(paths.APP_ROOT))
            else:
                QProcess.startDetached(sys.executable, [str(script)] + rest,
                                       str(paths.APP_ROOT))
        except Exception as exc:  # noqa: BLE001 —— 起不来就留着窗口，别把用户扔在半路
            QMessageBox.warning(self, "重启失败", f"{type(exc).__name__}: {exc}\n请手动关掉再打开。")
            return
        QApplication.quit()

    # ---- 凭证 ----
    def refresh_credentials(self) -> None:
        """顶部只显示掩码；没有凭证时标红并在文案里点明出路。"""
        try:
            info = credentials_mod.describe()
        except Exception as exc:  # noqa: BLE001
            self.lbl_cred.setText(f"凭证读取失败：{exc}")
            return
        if info["token_set"]:
            self.lbl_cred.setStyleSheet("color:#888;")
            self.lbl_cred.setText(
                f"账号 {info.get('account_name') or info.get('account_id') or '—'}"
                f" ｜ 凭证 {info['token_masked']}")
        else:
            self.lbl_cred.setStyleSheet("color:#A32D2D;")
            self.lbl_cred.setText("凭证未设置 → 点「凭证…」填写")

    def on_credentials(self) -> None:
        dialog = CredentialDialog(self)
        dialog.exec()
        self.refresh_credentials()
        if getattr(dialog, "switched", False):
            self.ask_restart_for_account()

    # ---- 发包取最新数据 ----
    def on_fetch_clicked(self) -> None:
        self.on_fetch(confirm=True)

    def on_fetch(self, confirm: bool = True, reason: str = "", force: bool = False,
                 pace_reason: str = "") -> None:
        """一次完整的「确认 → 后台发包 → 落盘 → **写入数据库** → 刷新看板」。

        `confirm=False` 给「启动自动同步」用：不弹确认框，但走**同一条**发包路径
        （依然单发、不重试、不并发）。
        `pace_reason` 传 `lover_pace.REASON_*`；不传就按 `pace_reason_for()` 从
        `reason` 反推（中文原因永远推不出合法码，会回落 `auto-due`）。
        """
        if self._fetching:
            return
        self._fetch_auto = not confirm
        self._fetch_reason = reason
        self._fetch_force = bool(force)
        info = credentials_mod.describe()
        if not info["token_set"]:
            if confirm:
                answer = QMessageBox.question(
                    self, "还没有凭证",
                    "本机没有保存 access_token，无法发包取数据。\n\n要现在填写吗？")
                if answer == QMessageBox.Yes:
                    self.on_credentials()
            else:
                self.lbl_message.setStyleSheet("color:#633806;")
                self.lbl_message.setText(
                    "启动自动同步已跳过：还没有凭证（点「凭证…」填写，再点「⟳ 获取最新数据」）")
            return

        try:  # 只算签名、只展示，**这一句不会发包**
            prepared = fetch_mod.plan()
        except SystemExit as exc:
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(str(exc).strip())
            return
        except Exception as exc:  # noqa: BLE001
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(f"✗ 生成请求失败：{type(exc).__name__}: {exc}")
            return

        if confirm:
            box = QMessageBox(self)
            box.setWindowTitle("确认发送")
            box.setIcon(QMessageBox.Question)
            box.setText("要向服务器发 1 次 <b>POST /v1/game/farm/panorama</b>（不重试）吗？")
            box.setInformativeText(
                f"账号：{prepared['token_masked']}（{prepared['token_source']}）\n"
                f"业务参数：{prepared['params']}\n"
                f"取回后落盘到 data/responses/live/、写入本地数据库 {self.db_path.name}，并刷新看板。")
            box.setDetailedText("请求原文（access_token 已打码）\n\n" + prepared["request_text"])
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
            box.setDefaultButton(QMessageBox.Yes)
            box.button(QMessageBox.Yes).setText("发送")
            box.button(QMessageBox.Cancel).setText("取消")
            if box.exec() != QMessageBox.Yes:
                self.lbl_message.setStyleSheet("color:#888;")
                self.lbl_message.setText("已取消：没有发出任何请求。")
                return

        # ---- 频率闸门：手点也要过节流（防连点 / 防手抖，避免被当成机器节奏）----
        # ⚠ `pace_reason` 必须是 `lover_pace.REASON_*`：中文原因（"启动自动同步"）
        # 不在 `REASONS` 里会被回落成 `auto-due`，然后被「额度预算」挡在门外
        # （2026-10-19 实测：还差 13 分钟，启动同步一直发不出去）。
        pace_reason = pace_reason_for(confirm, reason, pace_reason)
        store_for_pace = self.tick_store()
        decision = None
        if store_for_pace is not None:
            try:
                decision = pace_mod.decide(store_for_pace, reason=pace_reason,
                                           policy=self.pace_policy,
                                           force=self.force_refresh or force)
            except Exception as error:  # noqa: BLE001 —— 节流器坏了就别自动发
                decision = None
                self.lbl_message.setStyleSheet("color:#A32D2D;")
                self.lbl_message.setText(f"✗ 采集节流检查失败（{type(error).__name__}）：已中止，"
                                         "没有发出任何请求")
                return
        if decision is not None and not decision.allowed:
            self._log_fetch_error(
                f"reason={reason!r} force={bool(force)} :: 节流：{decision.message}")
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(
                f"⏳ 这次不采集（节流）：{decision.message}"
                + ("　（想立刻取一次：勾上/打开「强制刷新」开关，或用 CLI `--force`）"
                   if self.force_refresh is False else ""))
            # 没发出去也算「本轮同步结束」：否则启动时被节流一次，通道会一直等
            self._first_sync_at = self._first_sync_at or time.time()
            # 启动对齐撞上**硬配额**（时/日上限，force 也越不过）时不能只干等闸门超时：
            # 2026-10-19 实测，1 小时 10 次刚好用满 → 启动同步被拒 → 120 秒后闸门放行
            # → 拿 8 分钟前的快照去收工厂/喂动物 → 20002 + 各吃 200 秒退避。
            # 配额通常几十秒就恢复，这里按 `wait_ms` 补一次（最多 3 次）。
            if (not confirm and pace_reason == pace_mod.REASON_STARTUP
                    and not self._first_sync_ok):
                delay = startup_retry_delay(decision, self._startup_retries)
                if delay:
                    self._startup_retries = int(self._startup_retries) + 1
                    QTimer.singleShot(delay, self._retry_startup_sync)
                    self.lbl_message.setText(
                        f"⏳ 启动同步的采集额度用满了：{decision.message}　"
                        f"约 {max(1, int(getattr(decision, 'wait_ms', 0)) // 1000)} 秒后"
                        f"自动补一次（第 {self._startup_retries}/3 次）")
            # 硬配额（时/日）不是「失败」，是「等一会儿就有」：
            # 记下恢复时刻，期间事件采集**静默**返回（否则每 20 秒一条 fetch-error.log +
            # 一次注定被拒的请求 —— 2026-10-19 实测两个号都在刷屏），到点自动补一次。
            if (getattr(decision, "code", "") in (pace_mod.CODE_QUOTA_HOUR,
                                                  pace_mod.CODE_QUOTA_DAY)
                    and int(getattr(decision, "wait_ms", 0) or 0) > 0):
                wait_ms = int(decision.wait_ms)
                self._quota_block_until = int(time.time() * 1000) + wait_ms
                self._log_fetch_error(
                    f"reason={reason!r} :: 配额用满，{wait_ms // 1000} 秒后自动补一次对齐")
                if not self._quota_retry_scheduled:
                    self._quota_retry_scheduled = True
                    QTimer.singleShot(min(wait_ms + 1500, 15 * 60_000),
                                      self._retry_after_quota)
            return

        # 自检模式：**任何路径都不许真发包**。`auto_sync`/`auto_harvest` 这些开关早就关了，
        # 但事件驱动采集（失步/仓库满）不看开关 —— 没有这条兜底，自检会真的发一个包出去。
        if getattr(self, "_selftest_no_send", False):
            self.lbl_message.setStyleSheet("color:#633806;")
            self.lbl_message.setText(f"自检模式：拦下这次发包（{reason or pace_reason}）")
            self._first_sync_at = self._first_sync_at or time.time()
            return

        self._fetching = True
        self.btn_fetch.setEnabled(False)
        self.btn_fetch.setText("请求中…")
        self.lbl_message.setStyleSheet("color:#185FA5;")
        self.lbl_message.setText(f"{reason + '：' if reason else ''}正在请求最新数据…（单发、不重试）")
        self._worker = FetchWorker(timeout=self.fetch_timeout, use_proxy=self.use_proxy,
                                   reason=pace_reason,
                                   # ⚠ 必须带上本次调用的 force：`lover_fetch.fetch()` 里还有一道
                                   # `decide()`。这里漏传 → 判断过了一次、发包前又被「快照太新」
                                   # 挡回来（2026-10-19 实拍：09:39:01 失步对齐 force=True 却
                                   # 报「当前快照只有 2 秒新」，包根本没发出去）。
                                   force=self.force_refresh or force, parent=self)
        self._worker.succeeded.connect(self.on_fetch_ok)
        self._worker.failed.connect(self.on_fetch_fail)
        self._worker.finished.connect(self.on_fetch_done)
        self._worker.start()

    def on_fetch_ok(self, result) -> None:
        summary = result.summary()
        overview = fetch_mod.summarize(result.doc)
        business = result.extra.get("result")
        if business is not None and business != 1 and not getattr(self, "_fetch_auto", False):
            # HTTP 200 但 result≠1：多半是 token 过期/会话失效，看板会显示成空数据。
            # 自动取数不弹框（模态框会卡住主线程 → 六条通道一起停摆）。
            QMessageBox.warning(self, "服务端返回异常",
                                f"HTTP 200，但 result={business}（正常应为 1）。\n"
                                "常见原因是 access_token 已过期，请点「凭证…」更新。")
        # 串号闸门：**token 属于哪个号，数据就只能进哪个库**。
        # 只换 token 不换库会把 A 号的地块/工厂 id 写成 B 号的快照，
        # 之后每一次操作都对着错的 id 发（2026-10-18 实测：Lv70 的数据写进 Lv12 的库）。
        try:
            info = probe_mod.parse(result.doc)
        except Exception:  # noqa: BLE001 —— 解析失败不拦，交给 persist 兜底
            info = None
        if info is not None and info.account_id and paths.ACTIVE_ACCOUNT != "default" \
                and info.account_id != paths.ACTIVE_ACCOUNT:
            QMessageBox.critical(
                self, "账号对不上（已中止入库）",
                f"这个 token 属于账号 {info.account_id}（{info.name} Lv{info.level}），\n"
                f"但当前看板用的是 {paths.ACTIVE_ACCOUNT}。\n\n"
                "数据没有写入，避免把两个号的地块/工厂混在同一个库里。\n"
                "请到「账号…」里添加这个 token（会按 token 前缀建独立库），"
                "切过去后再取数。")
            self.lbl_message.setStyleSheet("color:#A32D2D;")
            self.lbl_message.setText(
                f"✗ 已中止入库：响应对应账号 {info.account_id}，与当前账号 "
                f"{paths.ACTIVE_ACCOUNT} 不一致")
            return
        if info is not None and info.account_id == paths.ACTIVE_ACCOUNT:
            # 顺手把昵称/等级/容量刷新到账号表（只影响列表显示，不参与判定）
            try:
                probe_mod.remember(info)
                probe_mod.mark_synced(paths.ACTIVE_ACCOUNT)
            except Exception:  # noqa: BLE001
                pass
        stored = self.persist_to_db(result.doc, result)
        # 只读落盘的面板（宝箱 / 广告次数 / 农场签到）只读 `checkin_state.json`，
        # 而那几个段以前**只有真跑一次动作才写** —— 取回新数据后不同步，页面就会
        # 停在上次跑动作的那一刻（2026-10-20 用户实测：快照里是免费箱，页面写
        # 「要 3 个彩虹币」）。这里就地同步判据，重画前落到盘上。
        synced = self.sync_checkin_segments(result.doc)
        if "已入库" in str(stored):
            # 「这一份」真的写进库了才算同步成功：后面所有通道都以它为基线
            self._first_sync_ok = True
            self._refresh_fail = 0          # 成功一次就清掉事件采集的退避
        # 优先切到「数据库」这一项：取回的数据已经入库，看的就是库里的当前快照
        select: str | None = None
        store = db_store(self.db_path)
        if store is not None:
            select = DB_TARGET
        elif result.response_path and result.response_path.is_file():
            select = str(result.response_path)
        if select:
            self.reload_sources(select=select)
        self.lbl_message.setStyleSheet(
            "color:#633806;" if business not in (None, 1) else "color:#27500A;")
        tail = f"　｜　判据已同步：{'、'.join(synced)}" if synced else ""
        self.lbl_message.setText(
            f"✔ 已取回最新数据：{summary}　｜　{overview}　｜　{stored}{tail}")

    def sync_checkin_segments(self, doc: object) -> list[str]:
        """取回新数据后，把「只读落盘面板」的判据一并刷新。

        逻辑在模块级 `sync_panel_segments()` 里（CLI 的 `--fetch` 也走同一条），
        这里只把失败写进本号的 `fetch-error.log`。
        """
        return sync_panel_segments(doc, log=self._log_fetch_error)

    def persist_to_db(self, doc: object, result=None) -> str:
        """把响应写进本地数据库（并把来源标记为 fetch）。

        报文同时也落盘在 `data/responses/live/`：数据库是**查询/回写**用的权威视图，
        原始报文是**归档**，两者互为备份、随时能互相重建。
        """
        store = db_store(self.db_path)
        if store is None or doc is None:
            return "数据库不可用，未入库"
        meta = {
            "size": result.size if result is not None else 0,
            "status": f"HTTP {result.status}" if result is not None else "",
            "date": "",
            "request": (result.request_text or "").split("\n", 1)[0].strip() if result else "",
        }
        source = str(result.response_path) if result is not None and result.response_path else ""
        try:
            report = store.save_snapshot(doc, meta, source=source, kind="fetch")
        except SystemExit as exc:
            return f"未入库（{exc}）"
        except Exception as exc:  # noqa: BLE001 —— 入库失败不能影响看图
            return f"入库失败（{type(exc).__name__}: {exc}）"
        self.lbl_message.setToolTip(f"数据库 {self.db_path}\n{report.summary()}")
        return (f"已入库：{'新建' if report.created else '更新'}"
                f"快照 #{report.snapshot_id}（{report.msg_count} 段，{report.elapsed_ms} ms）")

    def auto_sync_once(self) -> None:
        """启动后自动同步一次 —— 用户要求「每次启动都取最新数据」。

        两条纪律：

        1. **快照够新就不发**（≤ `STARTUP_FRESH_MS`）：关掉再开、切账号回来，
           库里那份就是刚才取的，再发一次纯属白烧配额。
        2. 真发的时候用 `pace_reason=REASON_STARTUP` —— 它**不参与额度预算**
          （预算那条是给「全天平滑自动刷新」用的，启动对齐是一次性的）。
           以前这里传的是中文 `"启动自动同步"`，被回落成 `auto-due` 后
           撞上「额度预算」，通道只能一直 hold（2026-10-19 实测）。
        """
        if self._auto_attempted:
            return
        self._auto_attempted = True
        if not self.chk_sync.isChecked():
            self.lbl_message.setStyleSheet("color:#888;")
            self.lbl_message.setText("未开启启动自动同步（勾选开关可打开）。")
            return
        age = self._snapshot_age_ms()
        if age is not None and age <= STARTUP_FRESH_MS:
            # 快照够新：直接算「已对齐」，让六条通道立刻放行（不发包、不占配额）
            self._first_sync_ok = True
            self.lbl_message.setStyleSheet("color:#185FA5;")
            self.lbl_message.setText(
                f"启动对齐：本地快照 {max(1, int(age) // 1000)} 秒前刚取过，够新 —— "
                "不再发包，自动化照常开跑")
            self._log_fetch_error(
                f"reason='启动自动同步' skipped :: 快照龄 {int(age)} ms ≤ "
                f"{STARTUP_FRESH_MS} ms，直接用库里的")
            return
        # 启动这一发**强制**（仍受时/日配额约束）：
        # 库里的 panorama 文档是「上次采集那一刻」的原样，而操作回写只改了业务表。
        # 重启后如果直接拿这份文档跑通道，会把「已经收过的工厂/已经收过的动物」
        # 再收一遍 → 20002「另一半已经用掉了」（2026-10-19 实测）。
        # 启动先对齐一次服务端，是比「等 60s 节流窗口」更便宜的做法。
        self.on_fetch(confirm=False, reason="启动自动同步",
                      pace_reason=pace_mod.REASON_STARTUP, force=True)

    def _retry_startup_sync(self) -> None:
        """启动对齐被硬配额挡住后的补发（`on_fetch` 里按 `wait_ms` 约好的）。

        只补启动对齐这一件事：已经成功、正在发包、正在执行操作时直接放弃 ——
        这时候要么不需要，要么会让窗口「操作/发包」两个状态打架。
        """
        if self._first_sync_ok or self._fetching or self._acting or self._closing:
            return
        if not self.chk_sync.isChecked():
            return
        self.on_fetch(confirm=False,
                      reason=f"启动同步（额度恢复后补一次 {self._startup_retries}/3）",
                      pace_reason=pace_mod.REASON_STARTUP, force=True)

    def _retry_after_quota(self) -> None:
        """硬配额用满期间攒下的事件采集 → 额度恢复后补一次对齐。

        `on_fetch` 的节流分支只排一次（`_quota_retry_scheduled`），这里负责清标记、
        解除静默、走正常的事件采集入口 —— 期间所有的 `refresh_now()` 都被
        `_quota_block_until` 吞掉，所以不会出现「每 20 秒重试一次」的刷屏。
        """
        self._quota_retry_scheduled = False
        self._quota_block_until = 0
        if self._closing or self._fetching or self._acting:
            return
        self.refresh_now("采集额度恢复，补一次对齐")

    # ---- 数据库 ----
    def on_database(self) -> None:
        dialog = DatabaseDialog(self)
        dialog.exec()
        # 库里内容可能变了（导入/清理），刷新下拉但不动当前页
        self.refresh_targets()

    def refresh_targets(self) -> None:
        """只更新数据源下拉的**文案**（不发信号、不重新加载页面、不改选中项）。

        候选集合没变时**一个 item 都不动**：以前每次都 `clear()` 再重填，
        热更新频繁时下拉框会跟着闪（这也是「界面老在刷新」的一部分）。
        """
        current = str(self.cmb_source.currentData() or "")
        wanted = list(list_targets(self.db_path))
        existing = [(self.cmb_source.itemText(i), str(self.cmb_source.itemData(i) or ""))
                    for i in range(self.cmb_source.count())]
        if existing == [(label, str(value or "")) for label, value in wanted]:
            return                     # 一模一样：连选中项都不用碰
        self.cmb_source.blockSignals(True)
        self.cmb_source.clear()
        for label, value in wanted:
            self.cmb_source.addItem(label, value)
        index = self.cmb_source.findData(current)
        if index < 0 and current:      # 历史快照 db://<id> 不在候选里：原位补回去
            self.cmb_source.insertItem(0, source_option_label(current, self.db_path), current)
            index = 0
        self.cmb_source.setCurrentIndex(index if index >= 0 else 0)
        self.cmb_source.blockSignals(False)

    def select_source(self, target: str) -> None:
        """把下拉框切到某个数据源（不触发重新加载：调用方已经在加载了）。"""
        self.cmb_source.blockSignals(True)
        index = self.cmb_source.findData(target)
        if index < 0:
            self.cmb_source.insertItem(0, source_option_label(target, self.db_path), target)
            index = 0
        self.cmb_source.setCurrentIndex(index)
        self.cmb_source.blockSignals(False)

    def on_fetch_fail(self, message: str) -> None:
        self._log_fetch_error(
            f"reason={getattr(self, '_fetch_reason', '')!r} "
            f"force={getattr(self, '_fetch_force', False)} :: {message}")
        # 连续失败计数：`refresh_now()` 靠它递退（对坏 token 猛敲没有意义）
        self._refresh_fail = int(getattr(self, "_refresh_fail", 0) or 0) + 1
        self.lbl_message.setStyleSheet("color:#A32D2D;")
        self.lbl_message.setText(f"✗ {message}")
        # 自动取数失败**不弹模态框**：启动同步失败会卡住主线程（通道全部停摆），
        # 而且用户不在电脑前时根本没人点「确定」。状态行 + 日志足够。
        if getattr(self, "_fetch_auto", False):
            return
        QMessageBox.warning(self, "获取最新数据失败", message)

    def _log_fetch_error(self, message: str) -> None:
        """取数失败落盘（按账号），排查时不用靠「当时弹窗写了什么」。"""
        if getattr(self, "_selftest_no_send", False):
            return          # 自检不写真账号的日志（它的库是临时的，日志却是真的）
        try:
            path = paths.ACCOUNT_DIR / "fetch-error.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")
        except OSError:
            pass

    def on_fetch_done(self) -> None:
        invalidate_sources()          # 新报文已落盘：下次列数据源要重新扫
        self._fetching = False
        # 这一轮同步（无论成败）到此结束：放行自动化通道，别让它们一直等
        self._first_sync_at = self._first_sync_at or time.time()
        self.btn_fetch.setEnabled(True)
        self.btn_fetch.setText("⟳ 获取最新数据")

    def reload_sources(self, select: str | Path | None = None) -> None:
        """重建数据源下拉并载入指定项（新取回的数据已入库，所以默认选「数据库」）。

        重填下拉时要屏蔽信号，否则 `clear()` 会连带触发一轮 `load_source`。
        """
        target = str(select) if select else str(self.cmb_source.currentData() or "")
        invalidate_sources()
        self.cmb_source.blockSignals(True)
        self.cmb_source.clear()
        for label, value in list_targets(self.db_path):
            self.cmb_source.addItem(label, value)
        index = self.cmb_source.findData(target)
        if index < 0:
            self.cmb_source.insertItem(0, source_option_label(target, self.db_path), target)
            index = 0
        self.cmb_source.setCurrentIndex(index)
        self.cmb_source.blockSignals(False)
        self.load_source(target)



def source_label_of(path: Path) -> str:
    try:
        stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M")
    except OSError:
        stamp = ""
    return f"{path.name}  ·  {stamp}"


def source_option_label(target: str, db_path: Path | str = DB_PATH) -> str:
    """数据源下拉里某一项该显示成什么（数据库快照 / 报文文件 / 原样）。"""
    if not is_db_target(target):
        path = Path(target)
        return source_label_of(path) if path.is_file() else str(target)
    if target == DB_TARGET:
        store = db_store(db_path)
        try:
            return db_target_label(store.current_snapshot() if store else None)
        except Exception:  # noqa: BLE001
            return "【数据库】当前快照"
    store = db_store(db_path)
    snapshot = None
    try:
        snapshot = next((item for item in store.snapshots(limit=50)
                         if str(item.get("id")) == target.split("//", 1)[1]), None) if store else None
    except Exception:  # noqa: BLE001
        snapshot = None
    if snapshot:
        return db_target_label(snapshot).replace("【数据库】", "【数据库·历史】", 1)
    return f"【数据库】快照 {target.split('//', 1)[-1]}"


# ============================================================================
# 五、CLI
# ============================================================================

def resolve_source(path: Path | None) -> Path:
    if path is not None:
        if not path.is_file():
            raise SystemExit(f"✗ 文件不存在：{path}")
        return path
    if DEFAULT_SOURCE.is_file():
        return DEFAULT_SOURCE
    found = find_sources(limit=1)
    if not found:
        raise SystemExit("✗ 没找到任何抓包响应文件，请用 --file 指定")
    return found[0]


def grab_pages(target: str | Path, out_dir: Path, db_path: Path | str = DB_PATH,
               action_ctx=None) -> int:
    """逐页渲染成 PNG（交付截图 / 自检）。注意不要强设 offscreen：
    offscreen 平台的字体库里没有中文字体，截出来全是「□」。"""
    app = QApplication.instance() or QApplication(sys.argv[:1])
    doc, meta = load_target(target, db_path)
    cat = catalog_mod.get_catalog()
    pages = build_pages(doc, cat, meta, ctx=action_ctx)   # 给了上下文才截得到带按钮的操作台
    out_dir.mkdir(parents=True, exist_ok=True)
    # 把真鼠标指针挪开：Windows 11 风格会给悬停单元格画 accent 色高亮，
    # 截图里会出现一条莫名其妙的青色横带（第一版截图排查了半天的「选中高亮」就是它）。
    from PySide6.QtGui import QCursor

    QCursor.setPos(2, 900)
    written = 0
    for item in pages:
        widget = render_page(item)
        widget.resize(1280, 900)
        widget.show()
        app.processEvents()
        for _ in range(2):  # 让 FlowHost 的换行高度收敛
            app.processEvents()
        target = out_dir / f"{item['group']}-{item['title'].replace(' ', '')}.png"
        widget.grab().save(str(target))
        widget.close()
        written += 1
        print(f"  ✓ {target.name}（{item['badge']}）")
    return written


