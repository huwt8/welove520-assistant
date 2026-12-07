#!/usr/bin/env python3
"""welove520 的唯一路径真相 —— **一份程序、多个账号、各走各的库**。

账号口径（2026-10-18 起）
------------------------
以前换号要「把整个目录拷一份」，因为所有路径都钉死在 `APP_ROOT`。现在配置只有一份
（`config/accounts.json`），**数据按账号分目录**：

    welove520/
    ├─ welove520.py          入口（GUI）
    ├─ paths.py              本文件：路径的唯一真相
    ├─ accounts.py           账号注册表（id 取自 token 前缀 male_id）
    ├─ config/
    │   ├─ accounts.json     ★ 唯一配置：账号列表 + 当前账号 + 各自 token
    │   └─ samples.local.json 回归样本（**全局**，与账号无关）
    ├─ data/
    │   ├─ accounts/
    │   │   ├─ <account_id>/lover.sqlite3   该号的快照 / 订单 / 策略 / 流水
    │   │   ├─ <account_id>/responses/      该号的原始报文（含 live/）
    │   │   ├─ <account_id>/journal/        该号的操作日志（含 lane_log）
    │   │   ├─ <account_id>/ui_prefs.json   该号的界面开关（**按账号**）
    │   │   ├─ <account_id>/shots/          该号的截图（**按账号**）
    │   │   └─ <account_id>/errors.log      该号的异常栈
    │   ├─ catalog/          配置表（**全局**：所有号共用同一份道具/建筑表）
    │   ├─ samples/          离线样例报文（**全局**，只用于回归）
    │   └─ backup/           迁移前的整库备份（**全局**）
    └─ docs/                 接口与签名等技术文档

**为什么在 import 时定死**：全项目有 20 多处 `paths.DB_PATH`、`OUT_DIR = paths.RESPONSES_DIR`
这类模块级赋值，它们在 import 那一刻就把值抄走了。与其把每处都改成函数调用（改动面大、
容易漏），不如**启动时按 active 账号算一次**；切号 = 重启进程（1~2 秒，界面自己会做）。
这样业务模块一行都不用改，也不存在「切了号但某个模块还指着旧库」的半吊子状态。

原则
----
* 模块内**不要**再写 `Path(__file__).parent.parent` 之类的相对推算，一律 `import paths`；
* 目录可以不存在（首次运行），写之前调 `ensure_dirs()`；
* `APP_ROOT` 只用于「用户要挑文件」这类需要落到目录的场合，数据一律进账号目录。
"""

from __future__ import annotations

import sys
from pathlib import Path

import accounts as accounts_mod

APP_NAME = "welove520"
APP_TITLE = "welove520 · 农场自动化"
APP_VERSION = "1.1.0"

#: 本软件根目录（`paths.py` 所在目录）
APP_ROOT: Path = Path(__file__).resolve().parent

# ------------------------------------------------------------------ 全局（与账号无关）

#: 全部运行数据
DATA_DIR: Path = APP_ROOT / "data"
#: 配置表（全局：所有账号共用同一份道具/建筑表）
CATALOG_DIR: Path = DATA_DIR / "catalog"
CATALOG_PATH: Path = CATALOG_DIR / "farm_catalog_full.json"
BUILDING_CSV: Path = CATALOG_DIR / "farm_building_products.csv"
#: 截图输出（全局 —— 只在 `--shot` 没给目录时兜底，真正用的一律是账号目录）
SHOTS_DIR_GLOBAL: Path = DATA_DIR / "shots"
#: 离线样例报文（全局）
SAMPLES_DIR: Path = DATA_DIR / "samples"
#: 备份（全局）
BACKUP_DIR: Path = DATA_DIR / "backup"

#: 配置目录
CONFIG_DIR: Path = APP_ROOT / "config"
#: 账号表：**唯一配置源**
ACCOUNTS_PATH: Path = CONFIG_DIR / "accounts.json"
#: 回归样本（全局）
SAMPLES_PATH: Path = CONFIG_DIR / "samples.local.json"
#: 旧版单账号凭证：只作为一次性迁移来源，迁移后不再写它
LEGACY_CREDENTIALS_PATH: Path = CONFIG_DIR / "credentials.local.json"
#: 旧版**全局**界面开关：只作为一次性迁移来源（复制到各账号后改名为 .migrated）
LEGACY_UI_PREFS_PATH: Path = CONFIG_DIR / "ui_prefs.json"

#: 内置根证书包（Mozilla CA bundle）：系统信任库不全时兜底，见 `lover_api.ssl_context()`。
#: 这是**资源**不是数据（跟仓库一起走，不按账号分），缺失不致命 —— 退回系统信任库。
CA_BUNDLE_PATH: Path = APP_ROOT / "certs" / "ca-bundle.pem"

# ------------------------------------------------------------------ 按账号（import 时定一次）

#: 老用户第一次升级：把旧 `credentials.local.json` 里的号自动迁进账号表（幂等）
accounts_mod.migrate_legacy()

#: 当前账号 id（空 = 还没有任何账号，先落到 `default` 目录，界面会提示去建档）
#: 多开时 `--account <id>`（= 环境变量 `WELOVE520_ACCOUNT`）只影响这一个进程，
#: 账号表里的 active 不动 —— 两个窗口才能同时挂两个号。
ACTIVE_ACCOUNT: str = accounts_mod.resolve_active_id()

#: 这个进程是不是「多开窗口」（被 `--account` 指定），与账号表的 active 是否一致
ACCOUNT_OVERRIDE: bool = bool(accounts_mod.override_id())

#: 当前账号的数据目录
ACCOUNT_DIR: Path = accounts_mod.dir_of(ACTIVE_ACCOUNT)

#: 本地 SQLite（连同 `-wal` / `-shm` 一起备份）
DB_PATH: Path = ACCOUNT_DIR / "lover.sqlite3"
#: 发包落盘的原始请求/响应（原 `catch/re_lover`）
RESPONSES_DIR: Path = ACCOUNT_DIR / "responses"
#: panorama 取回的快照落盘
LIVE_DIR: Path = RESPONSES_DIR / "live"
#: 操作日志正文（jsonl）
JOURNAL_DIR: Path = ACCOUNT_DIR / "journal"
#: 通道流水（**按账号**：多开时两个窗口各写各的，不混在一起）
LANE_LOG_PATH: Path = JOURNAL_DIR / "lane_log.jsonl"
#: 界面异常留档（**按账号**，排查时只看这个号自己的栈）
ERROR_LOG_PATH: Path = ACCOUNT_DIR / "errors.log"
#: 界面开关的偏好（**按账号**：自动收获 / 自动跑订单 / 热更新 / 确认弹窗…）
#: 同一个号永远读同一份；两个号同时开，互不覆盖对方的开关。
UI_PREFS_PATH: Path = ACCOUNT_DIR / "ui_prefs.json"
#: 截图输出（**按账号**：两台窗口同时截图也不会混在一个目录里）
SHOTS_DIR: Path = ACCOUNT_DIR / "shots"
#: 「每日想你 / 纪念日 / 爱情树」最近一次落盘的状态（**按账号**：每个号一份打卡记录）
CHECKIN_STATE_PATH: Path = ACCOUNT_DIR / "checkin_state.json"
#: 打卡相关的**人写**配置（生日覆盖 / 是否看广告 / 施肥次数），程序只读不写
CHECKIN_CONFIG_PATH: Path = ACCOUNT_DIR / "checkin_config.json"
#: 农场市场的**物品名单 + 金币下限**（**按账号**：每个号的名单可以不同；界面可改）
MARKET_WATCH_PATH: Path = ACCOUNT_DIR / "market_watch.json"
#: 小动物找物品订单的**物品名单**（**按账号**：名单里的完成、名单外的取消）
NPC_ORDER_WATCH_PATH: Path = ACCOUNT_DIR / "npc_order_watch.json"
#: 火车的**装箱名单 + 开关**（**按账号**；空名单 = 车厢要什么装什么）
TRAIN_WATCH_PATH: Path = ACCOUNT_DIR / "train_watch.json"
#: 熊猫侦探社的**寻找名单 + 目标物品 + 开关**（**按账号**；目标为空 = 不自动寻找）
PANDA_WATCH_PATH: Path = ACCOUNT_DIR / "panda_watch.json"
#: 神秘商店的**自动兑换名单 + 扭蛋券开关 + 彩券/水晶保底**（**按账号**）
SECRET_SHOP_WATCH_PATH: Path = ACCOUNT_DIR / "secretshop_watch.json"


def ensure_dirs() -> None:
    """把需要的目录都建出来（幂等；不碰已有文件）。"""
    for path in (DATA_DIR, CATALOG_DIR, SHOTS_DIR_GLOBAL, SAMPLES_DIR, BACKUP_DIR,
                 CONFIG_DIR, ACCOUNT_DIR, RESPONSES_DIR, LIVE_DIR, JOURNAL_DIR, SHOTS_DIR):
        path.mkdir(parents=True, exist_ok=True)


def account_label() -> str:
    """当前账号的人话标签：`狂吃不胖 Lv70`。"""
    record = accounts_mod.resolve_active()
    if not record:
        return "（还没有账号）"
    name = record.get("name") or "未命名"
    level = record.get("level")
    gold = record.get("gold_coin")
    bits = [f"{name} Lv{level}" if level else name]
    if gold:
        bits.append(f"金币 {gold}")
    if ACCOUNT_OVERRIDE:
        bits.append("独立窗口")
    return " ｜ ".join(bits)


def describe() -> str:
    """一行摘要，便于 `--version` / 排查「到底读的哪个库」。"""
    db = DB_PATH
    size = f"{db.stat().st_size / 1024 / 1024:.1f} MB" if db.is_file() else "不存在"
    return (f"{APP_NAME} {APP_VERSION} ｜ 根目录 {APP_ROOT}\n"
            f"  账号 {ACTIVE_ACCOUNT}（{account_label()}）｜ 共 {len(accounts_mod.accounts())} 个号\n"
            f"  数据库 {db}（{size}）\n"
            f"  报文   {RESPONSES_DIR}\n"
            f"  日志   {JOURNAL_DIR}")


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    sys.stdout.write(describe() + "\n")
