#!/usr/bin/env python3
"""welove520 · 农场自动化 —— **完全独立运行**的桌面客户端（代码/数据/配置都在本目录）。

设计前提：**服务端只回状态，判断全在本地**。所有「该不该收、该不该交、该不该删单、
该不该补产、该不该卖」都由本地用库里的快照 + 配置表算出来，先出**预演**（选什么、
几条请求、请求原文、预期效果），确认后才发包；发包失败不重试、逐条新 ts 新签名。

数据来源（两条并行，都由同一个 `load_target()` 统一入口）
-------------------------------------------------------
1. **本地 SQLite 库**（首选）：`data/lover.sqlite3`，`db://current` 表示最新快照。
   启动时**先读它**（毫秒级，不用等网络），取回新数据后**写回它** —— 见 `lover_db.py`。
2. **抓包文件**：Reqable 导出的原始 HTTP 报文（例：
   `data/samples/获取所有状态信息/未命名文件夹/[20154] response_sweet.api.welove520.com_message.txt`
   = `POST /v1/game/farm/panorama` 的响应，**25 个 messages 段**）或纯 JSON。

数据库那条链路让「读」和「取」解耦：界面永远先拿库里的快照渲染，网络回来后再覆盖，
所以**启动不卡、断网也能看**。库里的 `raw_segment` 存的是每段原始 JSON，读回来与文件
源**逐段相等**（selftest 有硬验证），因此两者可以随时互换、互为备份。

**默认只读**：不连设备、不写业务文件。会「动」的地方全列在这里，一眼分清：
* 顶部「⟳ 获取最新数据」（`--fetch`）—— 向服务器**发一次** `POST /v1/game/farm/panorama`
  （只读快照；单发、不重试、发前弹请求原文二次确认），落盘 + 写库 + 刷新。
* **「⚙ 操作台」页（新增）** —— 在界面上直接**种地 / 收获 / 补账**：按钮只负责把
  「用户点了什么」发成信号，预演、前置校验、发包、回写全在 `lover_actions.py`（操作层），
  而它又全部复用 `harvest_lover_crops.py` / `plant_lover_crops.py` 的既有函数 ——
  请求拼装与回写逻辑**只有一份**，界面和 CLI 永远不会各说各话。
  纪律与脚本一致：点按钮先弹**预演**（选哪些地、几条请求、请求原文、预期效果），
  确认才发；每条请求发送前当场重取新 ts、重算签名；逐条、失败即停、绝不重试；
  服务端 `result==1` 才回写数据库并记流水。纯文件模式（`--no-db`）不摆按钮；
  `--no-actions` 只关按钮；`--no-confirm-actions` 关确认弹窗（前置校验永远在）。
* 启动自动同步 —— 勾选框（默认开，`--no-auto-sync` 关）：延迟 1.2s 后台走同一路径。

「数据变动时自动刷新界面」**只读**：只 `stat()` 数据源文件看指纹，不发包、不写任何文件。
写操作执行期间自动刷新会先让路（等回写落库后由 `load_source` 主动刷一遍）。

界面分布（照 `farm_dashboard/desktop_app.py` 的写法与配色）
--------------------------------------------------------
    顶部：标题 ｜ 账号摘要 ｜ 凭证状态 ｜ 数据源下拉 ｜ 打开文件… ｜ 重新加载
          ｜ ⟳ 获取最新数据 ｜ ⚙ 操作台 ｜ 数据库… ｜ 凭证…
    其下：☑ 启动时自动获取 ｜ ☑ 数据变动时自动刷新（热更新）｜ ☑ 写操作发送前弹确认 ｜ 状态
    ┌ 左侧导航（分组，QListWidget）┬ 右侧内容（QStackedWidget）──────────┐
    │ 操作：操作台                  │ 收获/种植/补账按钮 + 作物下拉 + 操作流水│
    │ 总览                          │ 指标卡片墙 + 账号卡片 + 25 段清单表   │
    │ 农场：农田/工厂/建筑/养殖/仓库 │ 一物一卡片（FlowHost 自适应换行）     │
    │ 经营：订单/火车/厨房           │ + 明细表（Interactive 列宽 + 过滤）   │
    │ 其他：障碍物/任务活动/打卡     │ + 标量键值表                          │
    │ 其余消息段（自动兜底）         │ 未被前面页认领的段，逐段展开          │
    │ 原始数据                       │ 段选择 + JSON + 配置表解析文本        │
    └──────────────────────────────┴──────────────────────────────────────┘

热更新（数据一变，界面**就地**刷新，不是重开程序）
----------------------------------------------
* `DataWatcher` 每秒看一眼数据源指纹（数据库 `lover.sqlite3` + `-wal` + `-shm` 的
  `mtime/size`，或报文文件），变了就发一次事件（抖动合并 400ms，免得连写多文件时刷几次）。
  **别的进程写库也算** —— 收获脚本回写后看板会自己变成空地状态。
* 刷新走 `apply_pages()`：按 **页 id** 做差量，三级粒度 ——
  `unchanged`（整页指纹没变，一个控件都不碰）/ `patched`（逐块 `_patch()` 就地改字，
  结构变了的块只重建那一块）/ `rebuilt`（区块序列变了才重建本页内容，滚动值仍保留）。
  窗口、左侧导航、`QStackedWidget`、当前停留的页、滚动位置、表格选择、原始段的选中项
  统统留着 —— 这是「不要像重新打开程序」的实现方式。
* 关掉：勾选框取消，或 `--no-auto-refresh`；查询间隔用 `--watch-interval`（默认 1000ms）。
* **三层各管一件事，谁也替不了谁**（2026-10-20 用户问「还有必要保留吗」后写清，详见文档 §73）：
  1. **数据变了** → `load_source()` → `apply_pages()` 差量 patch（唯一能发现「游戏里收了菜」的路）；
  2. **时间走了** → 每秒只重算**当前页**的「还剩 X」（零读库零发包；时间不会产生新数据包，
     `left_time` 不会自己减 —— 去掉它倒计时就停格）。它**不受「本地计时」开关控制**，
     窗口最小化时自动停；
  3. **通道跑完** → 回显一次（先比 `source_signature()`，没变直接返回，连库都不读）。

两层结构（可分别验证）
--------------------
1. **规划层（不碰 Qt）**：`build_pages(doc, cat)` 把响应翻成一份**声明式的页面计划**
   （纯 dict：页 → 区块 → 卡片/表格/键值）。`--dump` 就是打印这份计划。
2. **渲染层**：`Dashboard` 把页面计划渲染成 Qt 控件。

几处刻意的取舍
------------
* **每个字段都带原生键名**（`作物（plant_item_id）`、卡片标题 `玉米 #201002`）：
  这是调试视图 —— 看板上的每个值都能直接对回原始 JSON 的字段，不用再猜
  「剩余」到底是 left_time 还是 time_left。统一由 `fld()` / `titled()` 产出，
  selftest 有结构性不变式兜底（表头/键值首列/卡片标题必须带原生名）。
* `FlowLayout/FlowHost/AutoHeightScrollArea` 与 `farm_dashboard.desktop_app` **同源实现**
  —— 这里自带一份，是为了让 `http/` 家族保持「零设备依赖」：导入 desktop_app 会连带
  导入 `farm_dashboard.app`（有落盘副作用），看板不该因此依赖 adb / frida。
* 表格列宽一律 `Interactive` + 预设初值（**绝不用 ResizeToContents**）：见
  desktop_app `_build_data_tab` 的性能铁律（200 行 × 5 列曾慢 700 倍）。
* 582 个障碍物**不铺 582 张卡片**：先按种类汇总成卡片，明细进表格（截断 + 可搜索）。

用法
----
    python welove520.py                        # 打开看板（默认读库里最新快照）
    python welove520.py --file X.txt           # 指定报文/JSON 或 db://current
    python welove520.py --no-auto-refresh      # 关掉「数据变动自动刷新」（其它照旧）
    python welove520.py --watch-interval 300   # 自动刷新的查指纹间隔（毫秒）
    python welove520.py --no-db                # 纯文件模式（不用数据库）
    python welove520.py --db-import X.txt      # 把报文存进库后再开窗
    python welove520.py --fetch                # 先发包取最新数据（并入库），再开窗
    python welove520.py --fetch --dump         # 取最新数据并打印页面计划
    python welove520.py --dump                 # 只打印页面计划（不开窗）
    python welove520.py --selftest             # 离线自检（含离屏渲染 + 临时库，不发包）
    python welove520.py --shot data/shots             # 逐页截图存 PNG
    python lover_db.py                            # 数据库状态/表行数
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# 多开：`--account <id>` 必须**在 import paths 之前**处理 —— paths 在 import 那一刻
# 就把 DB_PATH / RESPONSES_DIR 按当前账号算死了。写进环境变量而不是直接改账号表，
# 是为了让「第二个窗口」不影响第一个窗口（切换靠重启的既有设计不变）。
for _index, _arg in enumerate(sys.argv):
    if _arg == "--account" and _index + 1 < len(sys.argv):
        os.environ["WELOVE520_ACCOUNT"] = sys.argv[_index + 1]

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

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
import farm_terrain as fter  # noqa: E402  （果树 / 花丛：状态口径 + 收获/复活/砍伐的接口说明）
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

# 2026-10-26 P3：页面构建函数按导航分组搬到 `ui/pages_*.py`（纯 dict，零 Qt）。
# 这里把名字导回来：`PAGE_BUILDERS`、`--dump`、自检、单页热更新全都不用改。
# 2026-10-31：「其他 / 其余 / 总览」三组下线，`pages_ref` 只剩 `page_raw`。
from ui.pages_daily import page_automation, page_checkin  # noqa: E402
from ui.pages_farm import (  # noqa: E402
    page_barn, page_factories, page_fields, page_goods, page_orchard, page_yards,
)
from ui.pages_biz import (  # noqa: E402
    page_kitchen, page_market, page_nest, page_npc, page_orders, page_panda, page_train,
)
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


# 2026-10-29 P3：主窗口与调度层（Dashboard / 三条 Worker 线程 / 数据源与页面计划的
# 全部胶水）搬到 `ui/dashboard.py`。这里把名字**原样导回**：main/CLI、外部模块
# （perf_probe / playbook / 各业务模块自检里的 viewer_mod.*）一个字都不用改。
from ui.dashboard import (  # noqa: E402,F401
    AUTO_FACTORY_INTERVAL_MS, AUTO_FACTORY_INTERVAL_SPREAD, AUTO_FACTORY_MAX_PER_DAY, AUTO_FEED_INTERVAL_MS,
    AUTO_FEED_INTERVAL_SPREAD, AUTO_FEED_MAX_PER_DAY, AUTO_ORDER_INTERVAL_MIN_MS, AUTO_ORDER_INTERVAL_MS,
    AUTO_ORDER_INTERVAL_SPREAD, AUTO_ORDER_MAX_PER_DAY, AUTO_SYNC_DELAY_MS, ActionWorker,
    BLOCK_BUILDERS, COUNTDOWN_ACTIONS_EVERY, COUNTDOWN_PAGES, COUNTDOWN_REFRESH_MS,
    DB_PATH, DB_TARGET, DEFAULT_PAGE, DEFAULT_SOURCE,
    Dashboard, ERROR_LOG_MAX_BYTES, ERROR_LOG_PATH, FetchWorker,
    GROUP_ORDER, LANE_RELOAD_DELAY_MS, LANE_RELOAD_MIN_GAP_MS, LANE_TICK_MS,
    LaneWorker, NAV_AUTO_MAX_WIDTH, NAV_MAX_WIDTH, NAV_MIN_WIDTH,
    NAV_PAD_WIDTH, NAV_SAVE_DELAY_MS, PAGE_BUILDERS, REFRESH_MERGE_MS,
    RESTOCK_PLANT_MAX_AGE_MS, SEARCH_DIRS, SILENT_LOCAL_ACTIONS, STALE_FETCH_MIN_MS,
    STARTUP_FRESH_MS, _LANE_PAGE_ACTIONS, _SOURCE_CACHE, _SOURCE_CACHE_TTL_MS,
    _STORE_CACHE, _file_stamp, attach_actions, build_pages,
    db_target_label, dump_plan, find_sources, grab_pages,
    group_rank, import_journal_kind, invalidate_sources, is_server_refusal,
    lane_status_after, list_targets, load_document, load_request_meta,
    load_target, log_error, open_accounts, pace_reason_for,
    recent_journal, render_page, resolve_auto_order_interval_ms, resolve_source,
    resolve_target, source_label, source_label_of, source_option_label,
    startup_retry_delay, switches, sync_panel_segments,
)


def run_checkin_cli(args) -> int:
    """命令行里的打卡三件套：`--checkin-state` / `--checkin-refresh` / `--checkin-now`。

    **不建窗口、不启通道**：跑完就退，方便塞进计划任务或 crontab。
    三条都不碰农场链路（不同域名、不同鉴权），所以不会和看板的采集抢配额。
    """
    if args.checkin_state:
        print(checkin_mod.describe())
        return 0
    try:
        if args.checkin_refresh:
            # 纯只读：`collect` 里一条 `/daily/miss` 都不会发
            result = checkin_mod.collect(with_tree=True)
        else:
            result = checkin_mod.daily_round(punch=True)
    except Exception as exc:  # noqa: BLE001 —— 命令行兜底，转成人话
        print(f"✗ 打卡失败：{type(exc).__name__}: {exc}")
        return 1
    for line in result["lines"]:
        print(line)
    for error in result["errors"]:
        print("✗", error)
    return 0 if result["ok"] else 1


def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description=f"{paths.APP_TITLE}（数据源：本地 SQLite 库 / 抓包报文）")
    parser.add_argument("--file", help="数据源：抓包报文/JSON 路径，或 db://current（默认：库里的当前快照）")
    parser.add_argument("--db", type=Path, default=db_mod.DEFAULT_DB,
                        help=f"本地数据库路径（默认 {db_mod.DEFAULT_DB}）")
    parser.add_argument("--account",
                        help="用哪个账号（多开用：只影响这一个进程，**不改**账号表的当前账号）。"
                             "账号 id 就是 token 前缀；用「账号…」窗口的「新窗口打开」会自动带上")
    parser.add_argument("--accounts", metavar="ID1,ID2",
                        help="**同时打开多个账号**：每个号一个独立窗口/进程（逗号分隔）。"
                             "各用各的库、锁与自动化通道，互不干扰")
    parser.add_argument("--open-all", action="store_true",
                        help="把账号表里的**每个号**都各开一个窗口（多账号同时挂机）")
    parser.add_argument("--no-db", action="store_true", help="禁用本地数据库（纯文件模式，方便排查）")
    parser.add_argument("--db-import", type=Path, action="append",
                        help="先把这个报文/JSON 导进数据库，再开窗（可重复）")
    parser.add_argument("--fetch", action="store_true",
                        help="先发包取一次最新数据（需凭证）并写入数据库，再用它开窗/规划")
    parser.add_argument("--no-auto-sync", action="store_true",
                        help="关闭「启动时自动获取最新数据」（默认开启：启动后自动发一次并更新数据库）")
    parser.add_argument("--no-auto-refresh", dest="auto_refresh", action="store_const",
                        const=False, default=None,
                        help="关闭「数据变动时自动刷新界面」；不给就按上次保存的选择"
                             "（默认开启：数据库/报文一变就就地热更新）")
    parser.add_argument("--auto-refresh", dest="auto_refresh", action="store_const",
                        const=True, help="强制开启「数据变动自动刷新」，忽略上次保存的选择")
    parser.add_argument("--watch-interval", type=int, default=WATCH_INTERVAL_MS,
                        help=f"自动刷新查指纹的间隔毫秒数（默认 {WATCH_INTERVAL_MS}）")
    parser.add_argument("--no-actions", action="store_true",
                        help="关掉「操作台」的写操作按钮（只读浏览模式；与 --no-db 同样安全）")
    parser.add_argument("--allow-multi", action="store_true",
                        help="跳过单实例锁（只给自检的启动冒烟用：它要和一个真看板同时跑，"
                             "抢不到锁会卡在弹窗里）")
    parser.add_argument("--no-login", dest="login_dialog", action="store_const",
                        const=False, default=None,
                        help="这次启动不弹「选择账号登录」直接进看板"
                             "（自检的启动冒烟必带：它不能卡在弹窗里等输入）")
    parser.add_argument("--no-cleanup", dest="cleanup", action="store_const",
                        const=False, default=None,
                        help="这次启动不做数据目录滚动回收（报文按天留 1 天 / 日志留 3 天 / "
                             "通道流水超 20MB 切）；"
                             "自检与离线探针必带，免得清理到真号目录")
    parser.add_argument("--no-confirm-actions", dest="confirm_actions", action="store_const",
                        const=False, default=None,
                        help="写操作不弹确认框；不给就按上次保存的选择"
                             "（默认弹：点按钮先看预演，确认后才发）")
    parser.add_argument("--no-tick-sync", dest="tick_sync", action="store_const",
                        const=False, default=None,
                        help="关闭「本地计时」（自动化不再按本地推算的到期时刻去收获/喂养）；"
                             "不给就按上次保存的选择。⚠ 它**不影响界面上的倒计时**："
                             "那些「还剩 X」由 --no-countdown 管（默认恒走）")
    parser.add_argument("--no-countdown", dest="countdown_refresh", action="store_const",
                        const=False, default=True,
                        help="关掉界面秒级倒计时重算（排查卡顿用；默认开 —— 它零发包、"
                             "零读库，只重算当前页的「还剩 X」）")
    parser.add_argument("--tick-interval", type=int, default=TICK_INTERVAL_MS,
                        help=f"本地计时心跳毫秒数（默认 {TICK_INTERVAL_MS}，只读库算倒计时）")
    parser.add_argument("--min-refresh-interval", type=float, default=None, metavar="SECONDS",
                        help=f"自动采集的最小间隔秒数（默认 "
                             f"{pace_mod.DEFAULT_POLICY.auto_min_interval_ms // 1000}）")
    parser.add_argument("--max-per-hour", type=int, default=None,
                        help=f"采集硬配额：每小时最多几次（默认 "
                             f"{pace_mod.DEFAULT_POLICY.max_per_hour}）")
    parser.add_argument("--max-per-day", type=int, default=None,
                        help=f"采集硬配额：24 小时最多几次（默认 "
                             f"{pace_mod.DEFAULT_POLICY.max_per_day}）")
    parser.add_argument("--quiet-hours", metavar="START-END", default=None,
                        help="安静时段（例 2-6）：这段时间不做自动采集（手点/强制仍可）")
    parser.add_argument("--force-refresh", action="store_true",
                        help="人工强制：跳过间隔/快照太新/失败退避（**不跳**时·日配额与安静时段）")
    parser.add_argument("--no-auto-harvest", dest="auto_harvest", action="store_const",
                        const=False, default=None,
                        help="关闭「农田自动收获」；不给就按上次保存的选择"
                             "（默认开：种植成功后按剩余时间排程，成熟即收）")
    parser.add_argument("--auto-orders", dest="auto_orders", action="store_const",
                        const=True, default=None,
                        help="开启「自动跑订单」（默认**关**：提交会扣仓库里的货；"
                             f"默认约 {AUTO_ORDER_INTERVAL_MS // 1000} 秒一轮（最短 "
                             f"{AUTO_ORDER_INTERVAL_MIN_MS // 1000} 秒）、"
                             "不设每日轮数上限（一直跑）、"
                             f"一轮最多交 {order_mod.DEFAULT_MAX_ORDERS} 单）")
    parser.add_argument("--no-auto-checkin", dest="auto_checkin", action="store_const",
                        const=False, default=None,
                        help="关闭「每日想你（打卡）」的自动通道；不给就按上次保存的选择"
                             "（默认开：一天一条写请求、纯收益。**注意**：它走小程序链路 "
                             "mp.welove520.com，与农场链路无关）")
    parser.add_argument("--auto-checkin", dest="auto_checkin", action="store_const", const=True,
                        help="强制开启每日想你（打卡）自动通道，忽略上次保存的选择")
    parser.add_argument("--no-auto-nest", dest="auto_nest", action="store_const",
                        const=False, default=None,
                        help="关闭「鸟巢每 30 分钟自动刷新」；不给就按上次保存的选择"
                             "（默认开：每 30 分钟一条只读 nestlist，有存量就 collect，"
                             "收鸟巢不花任何货币）")
    parser.add_argument("--auto-nest", dest="auto_nest", action="store_const", const=True,
                        help="强制开启鸟巢自动刷新，忽略上次保存的选择")
    parser.add_argument("--nest-now", action="store_true",
                        help="只刷一次鸟巢（一条只读 nestlist + 有存量就收）然后退出，不开窗")
    parser.add_argument("--no-auto-giftbox", dest="auto_giftbox", action="store_const",
                        const=False, default=None,
                        help="关闭「农场宝箱自动开」；不给就按上次保存的选择"
                             "（默认开：**只开 cost_rainbow_coin=0 的免费箱**，"
                             "要花彩虹币的连尝试请求都不发）")
    parser.add_argument("--auto-giftbox", dest="auto_giftbox", action="store_const",
                        const=True,
                        help="强制开启宝箱自动开（仍只开免费箱），忽略上次保存的选择")
    parser.add_argument("--no-auto-ad", dest="auto_ad", action="store_const",
                        const=False, default=None,
                        help="关闭「广告奖励自动领」（默认就是关）；不给就按上次保存的选择")
    parser.add_argument("--auto-ad", dest="auto_ad", action="store_const", const=True,
                        help="强制开启广告奖励自动领（随机奖励 + 体力）。"
                             "⚠ 服务端不校验 play_id，本质是「跳过广告直接领」，"
                             "次数与奖励仍在服务端留痕，自行判断风险")
    parser.add_argument("--no-auto-market", dest="auto_market", action="store_const",
                        const=False, default=None,
                        help="关闭「市场到刷新点自动买名单」；不给就按上次保存的选择"
                             "（默认开：只买 market_watch.json 名单里、且买完余额不低于"
                             "金币下限的格子；空名单 = 一格都不买）")
    parser.add_argument("--auto-market", dest="auto_market", action="store_const", const=True,
                        help="强制开启市场自动购买，忽略上次保存的选择")
    parser.add_argument("--market-now", action="store_true",
                        help="只跑一次市场（查货架 + 读余额 + 按名单买）然后退出，不开窗")
    parser.add_argument("--market-check", action="store_true",
                        help="只预演市场（查货架 + 读余额 + 算出会买哪几格，不下单）然后退出")
    parser.add_argument("--market-state", action="store_true",
                        help="打印上次市场快照（货架 / 名额 / 购买记录，不发包）然后退出")
    parser.add_argument("--no-auto-npc", dest="auto_npc", action="store_const",
                        const=False, default=None,
                        help="关闭「小动物订单按名单完成 / 取消」；不给就按上次保存的选择"
                             "（默认开：只动已到场的单，名单内完成、名单外取消；"
                             "空名单一单都不动，rainbow_coin 恒为 0）")
    parser.add_argument("--auto-npc", dest="auto_npc", action="store_const", const=True,
                        help="强制开启小动物订单自动处理，忽略上次保存的选择")
    parser.add_argument("--npc-now", action="store_true",
                        help="只跑一次小动物订单（读全景 + 按名单完成 / 取消）然后退出，不开窗")
    parser.add_argument("--npc-check", action="store_true",
                        help="只预演小动物订单（读全景 + 算出会完成/取消哪几单，不发写请求）然后退出")
    parser.add_argument("--npc-state", action="store_true",
                        help="打印上次小动物订单快照与名单（不发包）然后退出")
    parser.add_argument("--no-auto-train", dest="auto_train", action="store_const",
                        const=False, default=None,
                        help="关闭「火车领奖 / 装箱 / 缺货排产」；不给就按上次保存的选择"
                             "（默认开：可领的车厢领奖、库存够的车厢装箱、"
                             "缺什么按车厢需求量排产；不花彩虹币）")
    parser.add_argument("--auto-train", dest="auto_train", action="store_const", const=True,
                        help="强制开启火车自动处理，忽略上次保存的选择")
    parser.add_argument("--train-now", action="store_true",
                        help="只跑一次火车（读全景 + 领奖 + 装箱 + 缺货排产）然后退出，不开窗")
    parser.add_argument("--train-check", action="store_true",
                        help="只预演火车（读全景 + 算出会领/会装哪几节，不发写请求）然后退出")
    parser.add_argument("--train-state", action="store_true",
                        help="打印上次火车快照与名单（不发包）然后退出")
    parser.add_argument("--no-auto-panda", dest="auto_panda", action="store_const",
                        const=False, default=None,
                        help="关闭「熊猫侦探社自动找物 / 买数量最多那档」；不给就按上次保存的选择"
                             "（默认开：醒着没结果就按名单 find，拿到报价买数量最多的那档，"
                             "买完按服务端给的 sleep_left_time 等它睡；绝不自动雇佣）")
    parser.add_argument("--auto-panda", dest="auto_panda", action="store_const", const=True,
                        help="强制开启熊猫侦探社自动处理，忽略上次保存的选择")
    parser.add_argument("--checkin-now", action="store_true",
                        help="只做一次「今天想你」打卡（能打就打、打过就跳过）然后退出，不开窗")
    parser.add_argument("--checkin-refresh", action="store_true",
                        help="只刷新打卡/纪念日/爱情树状态到本地（一条写请求都不发）然后退出，不开窗")
    parser.add_argument("--checkin-state", action="store_true",
                        help="打印本地打卡状态（连签、本月出勤、纪念日）然后退出，不开窗")
    parser.add_argument("--auto-order-interval", type=float, default=None, metavar="SECONDS",
                        help="自动跑订单两轮之间的秒数（默认 "
                             f"{AUTO_ORDER_INTERVAL_MS // 1000}，最低 "
                             f"{AUTO_ORDER_INTERVAL_MIN_MS // 1000}；带 ±20%% 抖动）。"
                             "一轮只交一单，所以这个数≈两单之间的间隔")
    parser.add_argument("--auto-harvest-interval", type=float, default=None, metavar="SECONDS",
                        help="自动收获两轮之间的最小间隔秒数（默认 "
                             f"{auto_mod.DEFAULT_POLICY.min_interval_ms // 1000}）")
    parser.add_argument("--auto-harvest-max-rounds", type=int, default=None,
                        help="自动收获每天最多几轮（默认 "
                             f"{auto_mod.DEFAULT_POLICY.max_rounds_per_day} = 不限；"
                             "传正数才限制）")
    parser.add_argument("--token", help="access_token（默认读环境变量 LOVER_ACCESS_TOKEN 或 credentials.local.json）")
    parser.add_argument("--fv", help=f"fv 客户端版本号（默认 {credentials_mod.DEFAULT_FV}，非凭证）")
    parser.add_argument("--timeout", type=float, default=fetch_mod.DEFAULT_TIMEOUT, help="发包超时秒数")
    parser.add_argument("--use-proxy", action="store_true", help="走系统代理（默认直连，绕开 Reqable）")
    parser.add_argument("--dump", action="store_true", help="只打印页面规划文本，不开窗")
    parser.add_argument("--out", type=Path, help="配合 --dump：把规划文本写到这里")
    parser.add_argument("--shot", type=Path, help="离屏逐页截图到该目录")
    parser.add_argument("--selftest", action="store_true", help="离线自检（规划层 + 离屏渲染 + 临时库，不发包）")
    parser.add_argument("--list", action="store_true", help="列出可用的数据源（数据库在最前）")
    args = parser.parse_args()

    # 老版本的全局开关（config/ui_prefs.json）**一次迁给所有已登记账号**：
    # 多开时谁先启动都得到同一份初值，之后各改各的、互不影响。
    try:
        migrated = ui_prefs.migrate_all()
        if migrated:
            print(f"界面开关已按账号分开（{len(migrated)} 个号继承了旧设置）：")
            for item in migrated:
                print(f"  → {item}")
    except Exception:  # noqa: BLE001 —— 迁移失败不该挡住启动（各号用默认值）
        pass

    db_path = Path(args.db)
    if args.no_db:
        appenv.DB_ENABLED = False

    # 打卡单次命令：**跑完就退**，不进窗口、不启通道（见 run_checkin_cli）
    if args.checkin_now or args.checkin_refresh or args.checkin_state:
        return run_checkin_cli(args)

    # 市场单次命令：跑完就退（不启通道、不开窗）
    if args.market_now or args.market_check or args.market_state:
        import farm_market as _fmkt
        if args.market_state:
            segment = _fmkt.state_of()
            print(_fmkt.describe(segment) if segment else "还没查过市场。")
            for row in _fmkt.rows(segment=segment):
                print(f"  · 槽位 {row['slot']}｜{row['name']}×{row['count']}｜"
                      f"{row['coin']} 币｜{row['state']}")
            watch = _fmkt.load_watch()
            print(f"名单：{len(watch['items'])} 种｜金币下限 {watch['min_gold_keep']}"
                  f"｜自动买 {'开' if watch['enabled'] else '关'}")
            return 0
        watch = _fmkt.load_watch()
        if args.market_check:
            market = _fmkt.fetch_market(timeout=args.timeout, use_proxy=args.use_proxy)
            print(market.get("message"))
            wallet = _fmkt.fetch_wallet(timeout=args.timeout, use_proxy=args.use_proxy)
            gold = wallet.get("gold") if wallet.get("status") == "success" else None
            print(wallet.get("message") if gold is not None else f"余额：{wallet.get('message')}")
            plan = _fmkt.plan(market.get("items") or [], watch, gold)
            print(f"\n会买 {len(plan['buys'])} 格（只预演，没下单）：")
            for one in plan["buys"]:
                print(f"  ✔ 槽位 {one['slot']}｜{one['name']}×{one['count']}｜{one['coin']} 币")
            for one in plan["skips"]:
                print(f"  · 槽位 {one['slot']}｜{one['name']}｜{one['reason']}")
            print(f"\n下次刷新：{_fmkt.refresh_text(market.get('next_refresh_ms'))}"
                  f"（{_fmkt.refresh_in(market.get('next_refresh_ms'))}）")
            return 0
        result = _fmkt.auto_buy(timeout=args.timeout, use_proxy=args.use_proxy)
        print(("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
              + str(result.get("message") or ""))
        for one in result.get("buys") or []:
            print(f"  · 槽位 {one['slot']}｜{one['name']}×{one['count']}"
                  f"｜花 {one['gold_cost']} 金币（{one['at']}）")
        print(f"下次刷新：{_fmkt.refresh_text(result.get('next_refresh_ms'))}")
        return 0 if result.get("status") in ("success", "skipped") else 1

    # 小动物订单单次命令：跑完就退（不启通道、不开窗）
    if args.npc_now or args.npc_check or args.npc_state:
        import farm_npc_order as _fnpc
        if args.npc_state:
            segment = _fnpc.state_of()
            print(_fnpc.describe(segment) if segment else "还没查过小动物订单。")
            for row in _fnpc.rows(segment=segment):
                print(f"  · 槽 {row['slot']}｜{row['item_text']}｜{row['coin']} 金币"
                      f"｜{row['appears']}（{row['wait']}）｜库存 {row['stock']}｜{row['state']}")
            watch = _fnpc.load_watch()
            print(f"名单：{len(watch['items'])} 种｜"
                  f"{_fnpc.MATCH_LABELS.get(watch['mode'], watch['mode'])}"
                  f"｜自动 {'开' if watch['enabled'] else '关'}")
            for entry in watch["items"]:
                print(f"  - {_fnpc.item_label(entry['item_id'])}")
            return 0
        if args.npc_check:
            pool = _fnpc.fetch_pool(timeout=args.timeout, use_proxy=args.use_proxy)
            print(pool.get("message"))
            if pool.get("status") != "success":
                return 1
            watch = _fnpc.load_watch()
            need_ids: list[int] = []
            for order in pool["orders"]:
                for item in order.get("items") or []:
                    if item["item_id"] not in need_ids:
                        need_ids.append(item["item_id"])
            if need_ids:
                print("订单要的货：" + "、".join(
                    f"{_fnpc.item_name(one)} {pool['stock'].get(one, 0)} 个"
                    for one in need_ids))
            else:
                print(f"库存：{len(pool['stock'])} 种")
            print(f"名单：{len(watch['items'])} 种｜"
                  f"{_fnpc.MATCH_LABELS.get(watch['mode'], watch['mode'])}"
                  f"｜自动 {'开' if watch['enabled'] else '关'}")
            todo = _fnpc.plan(pool["orders"], watch, pool["stock"])
            print(f"\n会完成 {len(todo['completes'])} 单、取消 {len(todo['refuses'])} 单"
                  f"（只预演，没发包）：")
            for one in todo["completes"]:
                print(f"  ✔ 槽 {one['order']['slot']}｜{one['order']['item_text']}"
                      f"｜{one['order']['coin']} 金币｜{one['why']}")
            for one in todo["refuses"]:
                print(f"  ✘ 槽 {one['order']['slot']}｜{one['order']['item_text']}"
                      f"｜{one['why']}")
            for one in todo["skips"]:
                print(f"  · 槽 {one['order']['slot']}｜{one['order']['item_text']}"
                      f"｜{one['reason']}")
            for one in todo["idle"]:
                print(f"  · 槽 {one['order'].get('slot')}｜{one['order']['item_text']}"
                      f"｜{one['reason']}")
            return 0
        result = _fnpc.auto_run(timeout=args.timeout, use_proxy=args.use_proxy)
        print(("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
              + str(result.get("message") or ""))
        for one in result.get("completed") or []:
            print(f"  ✔ 完成 槽 {one['slot']}｜{one['item_text']}"
                  f"｜+{one['gold_inc']} 金币 +{one['exp_inc']} 经验（{one['at']}）")
        for one in result.get("refused") or []:
            print(f"  ✘ 取消 槽 {one['slot']}｜{one['item_text']}｜{one['why']}")
        for one in result.get("skips") or []:
            print(f"  · 留着 槽 {one['order']['slot']}｜{one['order']['item_text']}"
                  f"｜{one['reason']}")
        return 0 if result.get("status") in ("success", "skipped") else 1

    # 火车单次命令：跑完就退（不启通道、不开窗）
    if args.train_now or args.train_check or args.train_state:
        import farm_train as _ftr
        if args.train_state:
            segment = _ftr.state_of()
            print(_ftr.describe(segment) if segment else "还没查过火车。")
            for row in _ftr.rows(segment=segment):
                slot = f"车厢 {row['slot']}" if row["slot"] else "—"
                print(f"  · {row['train']}｜{row['train_status']}｜{slot}｜"
                      f"{row['item']}×{row['count']}（库存 {row['stock']}）｜"
                      f"{row['box_status']}｜{row['note']}")
            watch = _ftr.load_watch()
            print(f"自动火车 {'开' if watch['enabled'] else '关'}"
                  f"｜装箱 {'开' if watch['auto_load'] else '关'}"
                  f"｜排产 {'开' if watch['auto_produce'] else '关'}"
                  f"｜单轮上限 {watch['max_loads']} 节")
            if watch["items"]:
                print("只装名单里的：" + "、".join(
                    _ftr.item_label(entry["item_id"]) for entry in watch["items"]))
            else:
                print("名单为空 = 车厢要什么装什么（不限制种类）")
            return 0
        if args.train_check:
            snap = _ftr.fetch_panorama(timeout=args.timeout, use_proxy=args.use_proxy)
            print(snap.get("message") or _ftr.trains_text(snap.get("trains") or []))
            if snap.get("status") != "success":
                return 1
            watch = _ftr.load_watch()
            for row in _ftr.rows(snap.get("trains") or []):
                slot = f"车厢 {row['slot']}" if row["slot"] else "—"
                print(f"  · {row['train']}｜{row['train_status']}｜{slot}｜"
                      f"{row['item']}×{row['count']}（库存 {row['stock']}）｜"
                      f"{row['box_status']}｜{row['note']}")
            plan_c = _ftr.plan_collect(snap.get("trains") or [])
            plan_l = _ftr.plan_load(snap.get("trains") or [], snap["stock"], watch)
            print(f"\n会领 {len(plan_c['collects'])} 列（只预演）：")
            for one in plan_c["collects"]:
                print(f"  ✔ {one['slots']}｜{one['item_text']}"
                      f"｜+{one['coin']} 金币 +{one['exp']} 经验")
            print(f"会装 {len(plan_l['loads'])} 节：")
            for one in plan_l["loads"]:
                print(f"  ✔ {one['train_item_id']} 车厢 {one['slot']}"
                      f"｜{one['name']}×{one['count']}")
            for one in plan_l["skips"]:
                print(f"  · {one.get('train_item_id')} 车厢 {one.get('slot')}"
                      f"｜{one.get('reason')}")
            gaps = _ftr.demand_of(snap.get("trains") or [], snap["stock"])
            if gaps:
                print("待生产（按车厢需求量，不看物品上限）：" + "、".join(
                    f"{_ftr.item_label(item_id)}×{count}" for item_id, count in gaps.items()))
            return 0
        result = _ftr.auto_run(store=db_store(db_path), timeout=args.timeout,
                               use_proxy=args.use_proxy)
        print(("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
              + str(result.get("message") or ""))
        for one in result.get("collects") or []:
            print(f"  ✔ 领奖 {one['slots']}｜约 +{one['coin']} 金币 +{one['exp']} 经验"
                  f"（{one['at']}）")
        for one in result.get("loads") or []:
            print(f"  ✔ 装箱 {one['train_item_id']} 车厢 {one['slot']}"
                  f"｜{one['name']}×{one['count']}（{one['at']}）")
        for line in (result.get("production") or {}).get("notes") or []:
            print(f"  · {line}")
        return 0 if result.get("status") in ("success", "skipped") else 1

    # 鸟巢单次命令：同样跑完就退（不启通道、不开窗）
    if args.nest_now:
        import farm_nest as _fnest
        result = _fnest.auto_collect(timeout=args.timeout, use_proxy=args.use_proxy)
        print(("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
              + str(result.get("message") or ""))
        for one in result.get("opens") or []:
            print(f"  · 巢 {one['item_id']} 收 {one['count']} 件（{one['at']}）")
        return 0 if result.get("status") in ("success", "skipped") else 1

    if args.list:
        for label, value in list_targets(db_path):
            print(f"{label}\n    {value}")
        return 0

    if args.db_import:
        store = db_store(db_path)
        if store is None:
            print("✗ 数据库不可用（--no-db 或打不开），无法导入")
            return 2
        for path in args.db_import:
            try:
                report = store.import_file(path)
            except SystemExit as exc:
                print(f"✗ {exc}")
                return 2
            print(f"已入库 {Path(path).name}：{report.summary()}")

    # ---- 多账号同时运行：一个号一个独立进程（各有各的库、锁、通道）----
    if args.accounts or args.open_all:
        return open_accounts(args.accounts, all_accounts=bool(args.open_all))

    target: str | None = None
    if args.fetch:
        print(f"发包：POST {fetch_mod.resolve_path(fetch_mod.ENDPOINT)}（单发、不重试）")
        try:
            result = fetch_mod.fetch(token=args.token, fv=args.fv, timeout=args.timeout,
                                     use_proxy=args.use_proxy)
        except Exception as exc:  # noqa: BLE001 —— CLI 兜底，转成人话
            print(f"✗ 请求失败：{type(exc).__name__}: {exc}")
            return 1
        print(f"结果：{result.summary()}")
        if not result.ok:
            return 1
        print(f"速览：{fetch_mod.summarize(result.doc)}")
        store = db_store(db_path)
        if store is not None:
            meta = {"size": result.size, "status": f"HTTP {result.status}",
                    "request": (result.request_text or "").split("\n", 1)[0].strip()}
            report = store.save_snapshot(result.doc, meta,
                                         source=str(result.response_path or ""), kind="fetch")
            print(f"入库：{report.summary()}")
            target = DB_TARGET
        else:
            target = str(result.response_path)
        # 宝箱 / 广告次数 / 农场签到只读 checkin_state.json —— 取回新数据后同步判据，
        # 否则命令行取完数再开窗，卡片还停在上次「跑动作」那一刻
        synced = sync_panel_segments(result.doc, log=lambda text: print(f"⚠ {text}"))
        if synced:
            print(f"判据已同步：{'、'.join(synced)}")

    target = target or resolve_target(args.file, db_path)

    if args.selftest:
        # 2026-10-29 P3：自检搬到 tests/selftest.py，按需 import —— 不跑自检就不付
        # 这 3.7k 行的 import 钱（ welove520 模块此时已完全初始化，无循环问题）
        from tests.selftest import selftest

        return selftest(target)

    doc, meta = load_target(target, db_path)
    cat = catalog_mod.get_catalog()
    # 操作层上下文：有库就建（操作台的按钮/作物下拉都靠它）；纯文件模式或 --no-actions 时为 None
    action_ctx = None
    if appenv.DB_ENABLED and not args.no_actions:
        try:
            action_ctx = actions_mod.load_context(db_path, timeout=args.timeout,
                                                 use_proxy=args.use_proxy)
        except SystemExit as exc:
            print(f"⚠ 操作台不可用（{exc}）—— 看板照常打开，只是不摆写操作按钮")
        except Exception as exc:  # noqa: BLE001 —— 建上下文失败不该挡住看图
            print(f"⚠ 操作台不可用（{type(exc).__name__}: {exc}）—— 看板照常打开")
    pages = build_pages(doc, cat, meta, ctx=action_ctx)

    if args.dump:
        text = dump_plan(pages)
        print(f"数据源：{target}")
        print(f"页面　：{len(pages)} 个 ｜ 消息段 {len(messages_of(doc))} 个 ｜ "
              f"配置表 道具 {len(cat.products)} / 建筑 {len(cat.buildings)}")
        print()
        print(text)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
            print(f"→ 已写入 {args.out}")
        return 0

    if args.shot:
        count = grab_pages(target, args.shot, db_path, action_ctx=action_ctx)
        print(f"已截图 {count} 张 → {args.shot}")
        return 0

    app = QApplication.instance() or QApplication(sys.argv)
    # 单实例锁（2026-10-17）：两个看板同时开着，各自的六条自动化通道会**各发一份**请求
    # ——实测同一个工厂被连收两次，一条 result=1、一条 20002。宁可不开第二个窗口。
    # 卡死排查开关（平时不用）：SWEET_AUTO_DUMP=20 → 每 20 秒把**所有线程**的栈写进 stderr。
    # 主线程被 Qt 事件循环卡住时，只有这种「定时器线程」还能把现场打出来。
    import os as _os
    if _os.environ.get("SWEET_AUTO_DUMP"):
        import faulthandler as _fh
        _fh.dump_traceback_later(int(_os.environ["SWEET_AUTO_DUMP"]), repeat=True)

    # ---- 数据目录滚动回收（2026-10-25；2026-11-05 收紧 + 扩到全部账号）----
    # 报文原件留最近 1 天、操作日志留 3 天、通道流水超 20MB 就切。
    # **每个账号都清一遍（含离线的）** —— 以前只清激活号，换过号之后旧号永远没人清。
    # 看板跑起来之后由 Dashboard 的每小时定时器接着清（不用重启也会按时回收）。
    if getattr(args, "cleanup", None) is not False:
        try:
            for _line in retention_mod.cleanup_all_accounts(accounts_mod.ACCOUNTS_DIR):
                print(f"🧹 {_line}")
        except Exception:  # noqa: BLE001 —— 清不掉旧文件是小事，挡住启动是大事
            pass

    # ---- 启动选号登录（2026-10-25）：先选「这次用哪个号」再进看板 ----
    # 多开（`--account` 已钉死本进程的号）与「没有账号」都不弹；弹窗里选了**别的号**
    # 就按「切换账号会重启看板」的既有约定重启进程 —— 放在拿单实例锁**之前**，
    # 本进程还没占任何资源，重启零成本。
    if (accounts_mod.accounts() and not accounts_mod.override_id()
            and args.login_dialog is not False):
        login = LoginDialog()
        login.exec()
        if login.need_restart:
            from PySide6.QtCore import QProcess
            script = Path(sys.argv[0]).resolve()
            QProcess.startDetached(sys.executable, [str(script)] + sys.argv[1:],
                                   str(paths.APP_ROOT))
            print(f"已切换到账号 {login.chosen}，重启看板中…")
            return 0
        if not login.chosen:
            return 0                     # 点了「退出」/关了窗口：不登录就不进看板

    if appenv.DASHBOARD_LOCK is None and not getattr(args, "allow_multi", False):
        try:
            import dashboard_lock as lock_mod

            # 锁按**账号**分：同一个号开两个窗口会各发一份请求（实测同一工厂被连收两次）；
            # 不同账号各有各的库、互不干扰，可以同时开（多账号同时运行就是靠这个）。
            # ⚠ 不用 Qt 的 QLockFile：窗口被强杀后它的陈旧锁判定在 Windows 上不可靠，
            #    会留下「这个账号已经有一个看板在跑」的假警报（2026-10-19 实拍）。
            lock = lock_mod.AccountLock(paths.ACCOUNT_DIR / "dashboard.lock",
                                        account=paths.ACTIVE_ACCOUNT)
            ok, why = lock.acquire()
            if not ok:
                m = QMessageBox(QMessageBox.Warning, "这个账号已经有一个看板在跑",
                                f"{why}\n\n"
                                "同一个号开两个窗口会各跑一套自动化通道，同一件事会被发两遍"
                                "（实测：同一座工厂被连收两次，一条成功一条报错）。\n\n"
                                "要看另一个号：关掉这个，或在「账号…」里用「新窗口打开」。\n"
                                "确实要重开同一个号，就先把旧窗口关掉。")
                m.exec()
                return 3
            if lock.took_over:
                # 接管了死进程留下的锁：写一行日志，事后能看出「为什么这次没被挡住」
                try:
                    with (paths.ACCOUNT_DIR / "fetch-error.log").open("a", encoding="utf-8") as fp:
                        fp.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 单实例锁：接管了已退出"
                                 f"进程 {lock.took_over} 留下的锁\n")
                except OSError:
                    pass
            appenv.DASHBOARD_LOCK = lock
        except Exception:  # noqa: BLE001 —— 拿不到锁不该让程序起不来（例如只读目录）
            pass
    policy_kwargs: dict = {}
    if args.min_refresh_interval:
        policy_kwargs["auto_min_interval_ms"] = int(args.min_refresh_interval * 1000)
        policy_kwargs["timer_min_interval_ms"] = max(policy_kwargs["auto_min_interval_ms"],
                                                     pace_mod.DEFAULT_POLICY.timer_min_interval_ms)
    if args.max_per_hour:
        policy_kwargs["max_per_hour"] = int(args.max_per_hour)
    if args.max_per_day:
        policy_kwargs["max_per_day"] = int(args.max_per_day)
    if args.quiet_hours:
        start, end = (int(x) for x in str(args.quiet_hours).split("-"))
        policy_kwargs["quiet_hours"] = (start, end)
    pace_policy = (pace_mod.Policy(**policy_kwargs) if policy_kwargs
                   else pace_mod.DEFAULT_POLICY)
    auto_kwargs: dict = {}
    if args.auto_harvest_interval:
        auto_kwargs["min_interval_ms"] = int(args.auto_harvest_interval * 1000)
    if args.auto_harvest_max_rounds:
        auto_kwargs["max_rounds_per_day"] = int(args.auto_harvest_max_rounds)
    auto_policy = (auto_mod.Policy(**auto_kwargs) if auto_kwargs
                   else auto_mod.DEFAULT_POLICY)
    window = Dashboard(target, pages, meta, fetch_timeout=args.timeout, use_proxy=args.use_proxy,
                       db_path=db_path, auto_sync=not args.no_auto_sync,
                       auto_refresh=args.auto_refresh,
                       watch_interval_ms=args.watch_interval,
                       action_ctx=action_ctx,
                       confirm_actions=args.confirm_actions,
                       tick_sync=args.tick_sync,
                       tick_interval_ms=args.tick_interval,
                       countdown_refresh=args.countdown_refresh,
                       pace_policy=pace_policy,
                       force_refresh=bool(args.force_refresh),
                       auto_harvest=args.auto_harvest,
                       auto_orders=args.auto_orders,
                       auto_checkin=args.auto_checkin,
                       auto_nest=args.auto_nest,
                       auto_giftbox=args.auto_giftbox,
                       auto_ad=args.auto_ad,
                       auto_market=args.auto_market,
                       auto_npc=args.auto_npc,
                       auto_train=args.auto_train,
                       auto_panda=args.auto_panda,
                       auto_order_interval_ms=(int(args.auto_order_interval * 1000)
                                               if args.auto_order_interval else None),
                       auto_policy=auto_policy)
    window._last_doc = doc
    window.fill(pages, meta)
    window.show()
    if window.auto_refresh:
        print(f"自动刷新：开（每 {args.watch_interval} ms 查一次数据源指纹；"
              f"变了就就地热更新，不重建窗口）｜关闭用 --no-auto-refresh")
    print(f"界面开关（按账号记住，本号：{paths.ACTIVE_ACCOUNT}）："
          f"自动化总开关={'运行中' if window.auto_master else '已停止'} "
          f"自动收获={int(window.auto_harvest)} "
          f"自动跑订单={int(window.auto_orders)} 每日想你={int(window.auto_checkin)} "
          f"本地计时={int(window.tick_sync)} "
          f"写确认={int(window.confirm_actions)} → {paths.UI_PREFS_PATH}")
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
