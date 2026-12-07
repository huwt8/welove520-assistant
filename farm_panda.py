#!/usr/bin/env python3
"""农场「熊猫侦探社」（阿福 / 小熊猫找物）—— 状态监控 + 自动寻找 + 自动买数量最多那档。

四条抓包把整条链路钉死了（2026-10-20 11:09~11:11，Reqable 记录 234 / 256 / 313 / 341）::

    POST /v1/game/farm/panda/hire    hire_id=1
      → {"result":1,"messages":[
           {"msg_type":30,"hire_left_time":86400000,"op_time":…},
           {"msg_type":103,"rainbow_coin_cost":15,"farm_id":"…"}]}      # 15 彩虹币 / 1 天

    POST /v1/game/farm/panda/find    item_id=901007
      → {"result":1,"messages":[
           {"msg_type":32,"findItemLeftTime":1792476642029,"panda_card_left_count":0,
            "items":[{"item_id":901007,"count":2,"id":165449458,"coin":20},
                     {"item_id":901007,"count":4,"id":165449459,"coin":37},
                     {"item_id":901007,"count":6,"id":165449460,"coin":49}]}]}

    POST /v1/game/farm/panda/buy     only_id=165449460
      → {"result":1,"messages":[
           {"msg_type":31,"sleep_left_time":7200000},                    # 买完睡 2 小时
           {"msg_type":103,"gold_cost":49},
           {"msg_type":102,"warehouses":[{"category":2,
              "items_inc":[{"item_id":901007,"count":6}]}]}]}

    POST /v1/game/farm/panda/find    （买完 2 分钟内再找）
      → {"result":20047,"error_msg":"小熊猫正在睡觉"}

三条 sig 都已在 `--selftest` 里 1:1 复现（ts / sig 逐字照抄抓包），所以能离线算签名、
纯发包，不需要 App / 模拟器 / hook。

状态从哪读
----------
**不额外查询**：进农场那份 `/v1/game/farm/panorama` 的第 4 段（`messages[3]`）就是
`msg_type=29`（客户端 `REDPANDA_INFO`），一次给全::

    {"msg_type":29,"hire_count":1,"hire_left_time":85712096,
     "sleep_left_time":6563755,"findItemLeftTime":-2,
     "panda_card_left_count":0,"op_time":1792466514959}

字段口径（逐字对齐客户端 `RedPandaManager.onInfo` / `RedPandaView.loadView`）：

| 字段 | 含义 | 判据 |
|---|---|---|
| `hire_count` | 已雇的小熊猫数（0 = 没雇） | `0` → 客户端会自己 `hire(0)`（新手免费 3 天） |
| `hire_left_time` | **剩余雇佣时长（相对 ms）** | `>0` = 已雇佣；雇佣到期是 `now + 它` |
| `panda_card_left_count` | 雇佣卡张数 | `>0` 也算「能干活」（`hire_end_time` 会被清空） |
| `sleep_left_time` | **还要睡多久（相对 ms）** | `>0` = 睡觉中，醒来时刻 = `now + 它` |
| `findItemLeftTime` | 本次搜寻结果**过期时刻（绝对 ms）** | `-2` / `<=0` = 没有待买结果；`>now` = 有结果没买 |

所以「是否已经雇佣」= `hire_left_time > 0` 或 `panda_card_left_count > 0`，
「能不能马上去找」= 已雇佣 且 `sleep_left_time<=0` 且 没有待买结果。

2 小时从哪来
------------
不是 find 的冷却，是**买完之后小熊猫要睡 2 小时**（`buy` 回的 `sleep_left_time=7200000`，
同一次抓包里 2 分钟后再 find 就是 `20047 小熊猫正在睡觉`）。而 `find` 出来的结果
**3 小时不买会重置**（`findItemLeftTime - op_time = 10800000`）。

本模块**不猜** 2 小时：每轮都读服务端给的 `sleep_left_time`，按它算醒来的绝对时刻，
到点再跑。就算哪天服务端改成 1 小时 / 4 小时，也不需要改代码。

买哪一档
--------
同一件物品服务端给**多档报价**（x2 / x4 / x6，各带一个 `id` 与 `coin`）。
`panda/buy` 的参数是 `only_id`（那一档的 `id`，不是 item_id），所以「买数量最多的」
= 按 `count` 降序取第一档。这里的 `plan_buy()` 就是这么做的，并且：

* `max_coin > 0` 时只买 `coin <= max_coin` 的档（**0 = 不限价**，与项目其它模块一致）；
* 金币余额（全景 `msg_type=2.gold_coin`）不够的档跳过 —— **不在本地赌服务端会不会拒**；
* 全部被挡 → 一个请求都不发，`reason` 写清是「超限价」还是「金币不够」。

名单与开关
----------
`data/accounts/<id>/panda_watch.json`::

    {"enabled": true,         # 总开关：关掉 = 自动化一条写请求都不发（手动按钮不受影响）
     "auto_find": true,       # 到点自动寻找
     "auto_buy": true,        # 找完（或已有结果）自动买数量最多那档
     "max_coin": 0,           # 单档最高价，0 = 不限
     "target_item_id": 0,     # 找哪一件（0 = 用名单第一个）
     "items": []}             # 寻找名单（可多件，第一件兜底当目标）

⚠ 与火车「空名单 = 不限」相反：这里**空名单 = 什么都不找**。找物是主动花钱的事
（买一档几十金币），必须有明确目标才动。

绝不自动雇佣
------------
`panda/hire` 花**彩虹币**（15 / 60 / 100，对应 1 / 5 / 10 天）。这条只提供**手动**
入口（`--hire 1` / 页面按钮），自动化里一次都不会调用。

落盘
----
写进 `checkin_state.json` 的 `farm_panda` 段（读-改-写、原子写），其余段原样保留。

命令行
------
    python farm_panda.py --check       # 只读：拉全景，打印雇佣 / 睡觉 / 结果 / 报价
    python farm_panda.py --run         # 真跑一轮：有结果就买，没结果就找 + 买
    python farm_panda.py --state       # 看上次落盘（不发包）
    python farm_panda.py --watch       # 打印名单与开关
    python farm_panda.py --find 901007 # 只寻找（不发购买请求）
    python farm_panda.py --buy         # 只买（用落盘里的报价，挑 count 最大）
    python farm_panda.py --refuse      # 放弃当前结果（服务端也会让它睡 2 小时）
    python farm_panda.py --hire 1      # 手动雇佣（花 15 彩虹币，1 天）
    python farm_panda.py --items       # 列可寻找物品（对齐游戏两个页签）
    python farm_panda.py --selftest
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import catalog as catalog_mod
import checkin_lover as checkin_mod
import credentials
import lover_api
import paths

#: 全景（唯一带 `msg_type=29` 的只读接口）
PATH_PANORAMA = "/v1/game/farm/panorama"
#: 只想问一次状态时用它（只读；客户端 `panadaQuery`）。长期超时率偏高，默认不靠它。
PATH_QUERY = "/v1/game/farm/panda/query"
#: 雇佣（**花彩虹币**，自动化里永不调用）
PATH_HIRE = "/v1/game/farm/panda/hire"
#: 让它去找某件物品（免费；结果 3 小时不买会重置）
PATH_FIND = "/v1/game/farm/panda/find"
#: 买下某一档（花金币；参数是那一档的 `id`）
PATH_BUY = "/v1/game/farm/panda/buy"
#: 放弃当前结果（会让它睡 `sleep_left_time`）
PATH_REFUSE = "/v1/game/farm/panda/refuse"

#: 全景请求参数（与其余农场模块逐字节一致）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1

MSG_INFO = 29            # REDPANDA_INFO（雇佣状态 / 睡觉 / 结果有效期）
MSG_HIRE = 30            # 雇佣回执（hire_left_time）
MSG_BUY = 31             # 购买回执（sleep_left_time）
MSG_FIND = 32            # 寻找回执（items 报价 / findItemLeftTime）
MSG_REFUSE = 33          # 放弃回执（sleep_left_time）
MSG_WAREHOUSE = 102      # 入库（items_inc）
MSG_BASIC_INFO = 103     # 金币 / 彩虹币增量
MSG_WAREHOUSE_SNAP = 3   # 全景里的仓库快照（判断仓里有几件，只用于展示）

#: 服务端返回码 → 人话
RESULT_NOTES = {
    160: "签名不对（endpoint 传错时会出现）",
    170: "token 失效",
    1201: "农场侧未初始化",
    20047: "小熊猫正在睡觉（买完 / 放弃后要睡 2 小时）",
    30001: "参数不对（item_id / only_id 抄错？）",
    30004: "条件不满足（状态变了？先重拉一次全景）",
}

#: 雇佣价格（客户端 `RedPandaHelpView`：15 / 60 / 100，活动期 ×0.8）
HIRE_COSTS = {1: 15, 2: 60, 3: 100}
#: 雇佣天数（文案用，来自客户端 label1/5/10）
HIRE_DAYS = {1: 1, 2: 5, 3: 10}

#: 配表 `category` → 人话（下拉里做前缀，一眼看出是哪一类）。
#: `0` = 配表里**没有 category 字段**的那 60 件「捡拾素材」（801xxx / 802xxx：
#: 花、贝壳、羽毛、矿石…），它们也是能搜的，单独归一组。
CATEGORY_LABELS = {
    0: "素材", 1: "作物", 2: "仓库", 3: "券/图纸", 4: "水晶", 5: "鱼料理",
    6: "鱼", 7: "木材", 8: "家具", 9: "金属", 10: "快餐", 11: "动物碎片",
    12: "碎片宝箱", 13: "挖掘/炸弹",
}
#: 客户端页签（`RedPandaView.updateBarn/updateStorage`）只看 `category 1 / 2`，
#: 仓库页还剔 `type ∈ {900,903,904,906}` 与「绑定道具」（`Storage.isBindProp`）。
#: **本工具不照它筛**（2026-10-20 用户要求：绑定斧头 / 木锯在页签里根本看不见，
#: 但 `panda/find` 只认 `item_id`、不挑类别，它们一样能搜）。这两个只留作说明。
CATEGORY_BARN = 1
CATEGORY_STORAGE = 2

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.4

#: 名单默认值。⚠ `items` 空 = **什么都不找**（与火车的「空 = 不限」相反，理由见模块头）
WATCH_DEFAULTS: dict = {"enabled": True, "auto_find": True, "auto_buy": True,
                        "max_coin": 0, "target_item_id": 0, "items": []}

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None
#: 测试钩子：名单路径覆盖（自检写临时文件，**绝不碰真账号的名单**）
WATCH_PATH_OVERRIDE: Path | None = None

TOKEN = "<ACCESS_TOKEN>"
#: 抓包签名回归样本（只存 params / ts / sig，不含 access_token）
CAPTURES = [
    {"path": PATH_HIRE, "params": {"hire_id": "1"}, "ts": 1792465825509,
     "sig": "01f5986fb04e24430a54a04db2e9cd50", "note": "234 · 11:10:25 雇佣 1 天"},
    {"path": PATH_FIND, "params": {"item_id": "901007"}, "ts": 1792465840484,
     "sig": "c7b5c4c22a5c25d5f5b6a06314de6e5f", "note": "256 · 11:10:40 找园艺刀"},
    {"path": PATH_BUY, "params": {"only_id": "165449460"}, "ts": 1792465877173,
     "sig": "c706ce74d68785b25f971c1b12f1eab8", "note": "313 · 11:11:17 买 x6 那档"},
]

#: 234 的原文响应
FIXTURE_HIRE = {
    "result": 1,
    "messages": [
        {"op_time": 1792465827058, "hire_left_time": 86400000, "msg_type": MSG_HIRE},
        {"rainbow_coin_cost": 15, "op_time": 1792465827058, "msg_type": MSG_BASIC_INFO,
         "farm_id": "985100000000001"},
    ],
}

#: 256 的原文响应（三档报价：x2 / x4 / x6）
FIXTURE_FIND = {
    "result": 1,
    "messages": [{
        "findItemLeftTime": 1792476642029, "panda_card_left_count": 0,
        "op_time": 1792465842028, "msg_type": MSG_FIND,
        "items": [
            {"item_id": 901007, "count": 2, "id": 165449458, "coin": 20},
            {"item_id": 901007, "count": 4, "id": 165449459, "coin": 37},
            {"item_id": 901007, "count": 6, "id": 165449460, "coin": 49},
        ],
    }],
}

#: 313 的原文响应
FIXTURE_BUY = {
    "result": 1,
    "messages": [
        {"sleep_left_time": 7200000, "op_time": 1792465878721, "msg_type": MSG_BUY},
        {"op_time": 1792465878721, "gold_cost": 49, "msg_type": MSG_BASIC_INFO,
         "farm_id": "985100000000001"},
        {"warehouses": [{"category": 2,
                         "items_inc": [{"item_id": 901007, "count": 6}]}],
         "op_time": 1792465878721, "msg_type": MSG_WAREHOUSE,
         "farm_id": "985100000000001"},
    ],
}

#: 341 的原文响应（买完立刻再找）
FIXTURE_SLEEP = '{"result":20047,"error_msg":"小熊猫正在睡觉"}'

#: 当前账号一次真实全景里的熊猫段（2026-10-20 11:21，买完 x6 之后）
FIXTURE_SNAPSHOT = {
    "result": 1,
    "messages": [{
        "sleep_left_time": 6563755, "hire_count": 1, "findItemLeftTime": -2,
        "panda_card_left_count": 0, "op_time": 1792466514959,
        "hire_left_time": 85712096, "msg_type": MSG_INFO,
    }],
}


# ============================================================================
# 一、读：panorama → 雇佣 / 睡觉 / 结果（只读）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def _messages_of(doc: object) -> list[dict]:
    if not isinstance(doc, dict):
        return []
    messages = doc.get("messages")
    return [m for m in messages or [] if isinstance(m, dict)] if isinstance(messages, list) else []


def _message_of(code: object) -> str:
    try:
        return RESULT_NOTES.get(int(code), "")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""


def item_name(item_id: object) -> str:
    """物品名；配置表没有就留空（不编名字）。"""
    return catalog_mod.get_catalog().name(item_id) or ""


def item_label(item_id: object) -> str:
    """带 ID 的标签（下拉 / 日志用）。"""
    name = item_name(item_id)
    return f"{item_id} {name}" if name else f"{item_id}（配置表没有这个 ID）"


def fmt_duration(ms: object) -> str:
    """毫秒 → 「1 时 49 分」/「12 分 30 秒」（页面倒计时用）。"""
    try:
        total = max(0, int(ms)) // 1000  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        return f"{total // 60} 分 {total % 60} 秒" if total % 60 else f"{total // 60} 分"
    hours, rest = divmod(total, 3600)
    return f"{hours} 时 {rest // 60} 分" if rest >= 60 else f"{hours} 时"


def fmt_clock(ms: object) -> str:
    """绝对毫秒 → `10-20 13:11`（≤0 显示 `—`）。"""
    try:
        value = int(ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    return datetime.fromtimestamp(value / 1000).strftime("%m-%d %H:%M")


def _deadline_ms(value: object, now_ms: int) -> int:
    """`findItemLeftTime` → 绝对截止毫秒。

    实测是**绝对毫秒**（1792476642029 = op_time + 3 小时）；没有结果时是 `-2`。
    防御：万一哪天变成相对毫秒（< 1e11），按 `now + 它` 解释。
    """
    number = _int(value)
    if number is None or number <= 0:
        return 0
    if number > 100_000_000_000:
        return number
    return now_ms + number


def fetch_snapshot(token: str | None = None, *, fv: str | int | None = None,
                   ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                   use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """拉一次全景 → 熊猫状态 + 金币 / 等级 / 库存（顺带）。**只读**。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "info": shape_info({}, now_ms or _now_ms()), "gold": None, "level": None,
                "stock": {}, "now_ms": now_ms or _now_ms(), "sent": 1, "ts": used_ts}
    result = parse_snapshot(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def parse_snapshot(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """全景响应 → `info`（已归一化）+ `gold` / `level` / `stock`。

    找不到 `msg_type=29` 不算失败：`status="success"`、`info.hired=False`，
    `message` 里说清「这份全景里没有熊猫段」—— 由调用方决定怎么提示。
    """
    now = now_ms if now_ms is not None else _now_ms()
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "info": shape_info({}, now), "gold": None, "level": None,
                "stock": {}, "now_ms": now, "sent": 1}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "info": shape_info({}, now), "gold": None, "level": None,
                "stock": {}, "now_ms": now, "sent": 1}

    code = _int(document.get("result"))
    messages = _messages_of(document)
    segment = next((m for m in messages if _int(m.get("msg_type")) == MSG_INFO), None)
    if code is not None and code != RESULT_OK and segment is None:
        return {"status": "error", "code": code,
                "message": f"服务端返回 {code} {_message_of(code)}".strip(),
                "info": shape_info({}, now), "gold": None, "level": None,
                "stock": {}, "now_ms": now, "sent": 1}
    if segment is None:
        return {"status": "success", "code": code,
                "message": "这份全景里没有熊猫段（msg_type=29）—— 可能还没解锁侦探社",
                "info": shape_info({}, now), "gold": None, "level": None,
                "stock": {}, "now_ms": now, "sent": 1}

    base = next((m for m in messages
                 if "name" in m and "level" in m), {})
    stock = stock_map(next((m for m in messages
                            if _int(m.get("msg_type")) == MSG_WAREHOUSE_SNAP), None))
    return {"status": "success", "code": code, "message": "",
            "info": shape_info(segment, now),
            "gold": _int(base.get("gold_coin")), "level": _int(base.get("level")),
            "stock": stock, "op_time": _int(segment.get("op_time")) or now,
            "now_ms": now, "sent": 1}


def shape_info(raw: object, now_ms: int) -> dict:
    """`msg_type=29` → 归一化状态（绝对时刻都算好，落盘后不再随时间漂）。"""
    raw = raw if isinstance(raw, dict) else {}
    now = int(now_ms)
    hire_left = max(0, _int(raw.get("hire_left_time")) or 0)
    sleep_left = max(0, _int(raw.get("sleep_left_time")) or 0)
    cards = max(0, _int(raw.get("panda_card_left_count")) or 0)
    hire_count = max(0, _int(raw.get("hire_count")) or 0)
    deadline = _deadline_ms(raw.get("findItemLeftTime"), now)
    hired = hire_left > 0 or cards > 0
    return {
        "hired": hired,
        "hire_count": hire_count,
        "hire_left_ms": hire_left,
        "hire_end_ms": now + hire_left if hire_left else 0,
        "cards": cards,
        "sleep_left_ms": sleep_left,
        "sleeping": sleep_left > 0,
        "wake_at_ms": now + sleep_left if sleep_left else 0,
        "has_result": deadline > now,
        "result_deadline_ms": deadline,
        "result_left_ms": max(0, deadline - now) if deadline > now else 0,
        "can_find": bool(hired and sleep_left <= 0 and deadline <= now),
        "op_time": _int(raw.get("op_time")) or now,
        "at_ms": now,
    }


def stock_map(segment: object) -> dict[int, int]:
    """`msg_type=3.warehouses[]` → `{item_id: count}`（跨类目求和）。"""
    out: dict[int, int] = {}
    if not isinstance(segment, dict):
        return out
    for warehouse in segment.get("warehouses") or []:
        if not isinstance(warehouse, dict):
            continue
        for item in warehouse.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_id = _int(item.get("item_id"))
            if item_id is None:
                continue
            out[item_id] = out.get(item_id, 0) + (_int(item.get("count")) or 0)
    return out


def offers_of(rows: object) -> list[dict]:
    """`items` 数组 → 归一化报价，按「数量降序、价格升序、id 升序」排好。

    服务端顺序**不定**（旧实现直接取第一个，结果买到了数量最少那档），所以排序在这里
    一次做死：`plan_buy()` 与页面表都读这份顺序。
    """
    offers: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        offer_id = _int(row.get("id"))
        count = _int(row.get("count")) or 0
        coin = _int(row.get("coin")) or 0
        item_id = _int(row.get("item_id")) or 0
        if offer_id is None or count <= 0:
            continue
        offers.append({"id": offer_id, "item_id": item_id,
                       "name": item_name(item_id), "count": count, "coin": coin,
                       "unit": round(coin / count, 2) if count else 0.0})
    offers.sort(key=lambda one: (-one["count"], one["coin"], one["id"]))
    return offers


def plan_buy(offers: list[dict], *, max_coin: int = 0, gold: int | None = None) -> dict:
    """挑「数量最多」的那一档，并说明为什么是它 / 为什么一个都不能买。

    * `max_coin > 0`：只买单价不超过它的档（**0 = 不限价**）；
    * `gold` 给了：金币余额不够的档直接跳过（不赌服务端会不会拒）；
    * 都被挡：`pick=None`，`reason` 写清是「超限价」还是「金币不够」。
    """
    ranked = sorted(list(offers or []),
                    key=lambda one: (-int(one.get("count") or 0),
                                     int(one.get("coin") or 0),
                                     int(one.get("id") or 0)))
    blocked_price = blocked_gold = 0
    for offer in ranked:
        if max_coin > 0 and offer["coin"] > max_coin:
            blocked_price += 1
            continue
        if gold is not None and offer["coin"] > gold:
            blocked_gold += 1
            continue
        return {"pick": offer, "blocked_price": blocked_price, "blocked_gold": blocked_gold,
                "reason": (f"数量最多的一档：{offer['count']} 件 / {offer['coin']} 金币"
                           f"（{offer.get('unit', round(offer['coin'] / offer['count'], 2))}"
                           " 金币一件）")}
    parts = []
    if blocked_price:
        parts.append(f"{blocked_price} 档超过限价 {max_coin}")
    if blocked_gold:
        parts.append(f"{blocked_gold} 档金币不够（余额 {gold}）")
    if not parts:
        parts.append("没有可买的档（报价是空的）")
    return {"pick": None, "blocked_price": blocked_price, "blocked_gold": blocked_gold,
            "reason": "；".join(parts) + " —— 一个请求都没发"}


# ============================================================================
# 二、名单与开关（纯本地）
# ============================================================================

def watch_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    return Path(WATCH_PATH_OVERRIDE) if WATCH_PATH_OVERRIDE else paths.PANDA_WATCH_PATH


def normalize_watch(doc: object) -> dict:
    """任意形状 → 归一化：坏字段丢掉、`item_id` 统一 int、去重保序、目标必须在名单里。"""
    watch = {"enabled": bool(WATCH_DEFAULTS["enabled"]),
             "auto_find": bool(WATCH_DEFAULTS["auto_find"]),
             "auto_buy": bool(WATCH_DEFAULTS["auto_buy"]),
             "max_coin": int(WATCH_DEFAULTS["max_coin"]),
             "target_item_id": 0,
             "items": []}
    if not isinstance(doc, dict):
        return watch
    for key in ("enabled", "auto_find", "auto_buy"):
        if key in doc:
            watch[key] = bool(doc.get(key))
    coin = _int(doc.get("max_coin"))
    watch["max_coin"] = max(0, coin or 0)
    seen: set[int] = set()
    for raw in (doc.get("items") or []):
        if isinstance(raw, dict):
            item_id = _int(raw.get("item_id"))
            name = str(raw.get("name") or "").strip()
        else:
            item_id, name = _int(raw), ""
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        watch["items"].append({"item_id": item_id, "name": name or item_name(item_id)})
    target = _int(doc.get("target_item_id")) or 0
    if target not in seen:
        target = watch["items"][0]["item_id"] if watch["items"] else 0
    watch["target_item_id"] = target
    return watch


def load_watch(path: Path | str | None = None) -> dict:
    """读名单文件；不存在 / 坏了 → 默认（**空名单 = 不自动寻找**）。"""
    target = watch_path(path)
    if not target.is_file():
        return dict(WATCH_DEFAULTS, items=[])
    try:
        return normalize_watch(json.loads(target.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return dict(WATCH_DEFAULTS, items=[])


def save_watch(watch: dict, *, path: Path | str | None = None) -> dict:
    """写名单文件（原子写：先 `.tmp` 再 replace）。"""
    target = watch_path(path)
    normalized = normalize_watch(watch)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    temp.replace(target)
    return normalized


def target_item(watch: dict) -> int:
    """这一轮要找哪件：`target_item_id` → 名单第一个 → 0（不找）。"""
    target = _int((watch or {}).get("target_item_id")) or 0
    if target:
        return target
    entries = (watch or {}).get("items") or []
    return int(entries[0]["item_id"]) if entries else 0


def findable_items(*, level: int = 0, stock: dict[int, int] | None = None,
                   only_unlocked: bool = False) -> list[dict]:
    """**全部**物品（`find` 只认 `item_id`，服务端不挑类别）。

    2026-10-20 改口径：以前照客户端两个页签筛（`category 1/2`，仓库页还剔 `type∈
    {900,903,904,906}` 与绑定道具），结果**绑定斧头 901005 / 绑定木锯 901006 / 电锯
    905005 / 家具 / 鱼 / 木材 / 碎片 全都选不到** —— 可它们照样能搜。现在：

    * 配表里有名字的物品**全列**（含没有 `category` 的 801/802「捡拾素材」）；
    * **不按等级过滤**（`level_unlock` 只展示）—— 等级是「能不能用」，不是「能不能找」；
      真要按等级筛就传 `only_unlocked=True`；
    * **不按库存过滤**（仓里 0 件也能找）。

    返回每项带 `category_label` / `bound`（名字以「绑定」开头）/ `label`（下拉直接用，
    形如 `仓库·绑定斧头（901005）〔2件〕`），以及 `stock`（仓里有几件，只展示）。
    """
    catalog = catalog_mod.get_catalog()
    # 库存表的 key 可能是 int（`stock_map()`）也可能是 str（JSON 读回来的），先归一化，
    # 否则 `stock.get(901005)` 永远 miss，label 上的〔N件〕就永远不出现。
    raw_stock = stock if isinstance(stock, dict) else {}
    have_map: dict[int, int] = {}
    for key, value in raw_stock.items():
        item_id = _int(key)
        if item_id is not None:
            have_map[item_id] = _int(value) or 0
    rows: list[dict] = []
    for entry in catalog.products.values():
        item_id = _int(entry.get("item_id"))
        if item_id is None:
            continue
        raw = entry.get("raw_config")
        raw = raw if isinstance(raw, dict) else {}
        name = catalog.name(item_id) or f"{item_id}（配置表没有名字）"
        category = _int(raw.get("category")) or 0
        unlock = _int(raw.get("level_unlock")) or 0
        if only_unlocked and level > 0 and not (0 < unlock <= level):
            continue
        have = int(have_map.get(item_id, 0) or 0)
        label = f"{CATEGORY_LABELS.get(category, f'分类{category}')}·{name}（{item_id}）"
        if have:
            label += f"〔{have}件〕"
        rows.append({"item_id": item_id, "name": name, "label": label,
                     "category": category,
                     "category_label": CATEGORY_LABELS.get(category, f"分类{category}"),
                     "type": _int(raw.get("type")) or 0,
                     "level_unlock": unlock,
                     "bound": name.startswith("绑定"),
                     "stock": have})
    # 排序照顾「日常真会找的」：作物 → 仓库 → 其它分类 → 无分类的素材（801/802）垫底。
    rows.sort(key=lambda one: (0 if one["category"] == CATEGORY_BARN else
                               1 if one["category"] == CATEGORY_STORAGE else
                               3 if not one["category"] else 2,
                               one["name"], one["item_id"]))
    return rows


# ============================================================================
# 三、写：找 / 买 / 放弃 / 雇佣（签名本地算）
# ============================================================================

def find_once(item_id: int | str, token: str | None = None, *,
              fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """让它去找某件物品（**免费**）。回执带三档报价 + 结果过期时刻。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_FIND, {"item_id": item_id},
                                                         token, fv)
    try:
        status, text = _send(PATH_FIND, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "offers": [], "ts": used_ts, "sent": 1}
    result = parse_find(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def parse_find(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """`panda/find` 回执 → 报价 + 结果截止时刻。"""
    now = now_ms if now_ms is not None else _now_ms()
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "offers": [], "sent": 1}
    code = _int(document.get("result")) if isinstance(document, dict) else None
    if code is None or code != RESULT_OK:
        note = _message_of(code)
        text_msg = str((document or {}).get("error_msg") or "") if isinstance(document, dict) else ""
        return {"status": "error", "code": code,
                "message": f"服务端返回 {code} {text_msg or note}".strip(),
                "offers": [], "sent": 1}
    segment = next((m for m in _messages_of(document)
                    if _int(m.get("msg_type")) == MSG_FIND), None)
    if segment is None:
        return {"status": "error", "code": code,
                "message": "回执里没有 msg_type=32（寻找结果）—— 参数或账号状态不对",
                "offers": [], "sent": 1}
    offers = offers_of(segment.get("items"))
    deadline = _deadline_ms(segment.get("findItemLeftTime"), now)
    return {"status": "success" if offers else "skipped", "code": code,
            "message": (f"找到 {len(offers)} 档报价（最多 {offers[0]['count']} 件）"
                        if offers else "服务端没给任何报价（这件物品可能不能找）"),
            "offers": offers, "deadline_ms": deadline,
            "cards": max(0, _int(segment.get("panda_card_left_count")) or 0),
            "item_id": offers[0]["item_id"] if offers else None,
            "now_ms": now, "sent": 1}


def buy_once(only_id: int | str, token: str | None = None, *,
             fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
             use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """买下某一档（**花金币**）。参数是那一档的 `id`（不是 item_id）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_BUY, {"only_id": only_id},
                                                         token, fv)
    try:
        status, text = _send(PATH_BUY, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "sent": 1, "ts": used_ts}
    result = parse_buy(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def parse_buy(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """`panda/buy` 回执 → 睡多久 / 花多少金币 / 入库几件。"""
    now = now_ms if now_ms is not None else _now_ms()
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "sent": 1}
    code = _int(document.get("result")) if isinstance(document, dict) else None
    if code is None or code != RESULT_OK:
        note = _message_of(code)
        text_msg = str((document or {}).get("error_msg") or "") if isinstance(document, dict) else ""
        return {"status": "error", "code": code,
                "message": f"服务端返回 {code} {text_msg or note}".strip(), "sent": 1}
    messages = _messages_of(document)
    sleep_left = 0
    gold_cost = 0
    items: list[dict] = []
    for one in messages:
        kind = _int(one.get("msg_type"))
        if kind in (MSG_BUY, MSG_REFUSE) and _int(one.get("sleep_left_time")) is not None:
            sleep_left = max(0, _int(one.get("sleep_left_time")) or 0)
        if kind == MSG_BASIC_INFO and _int(one.get("gold_cost")) is not None:
            gold_cost = _int(one.get("gold_cost")) or 0
        if kind == MSG_WAREHOUSE:
            for warehouse in one.get("warehouses") or []:
                for item in (warehouse or {}).get("items_inc") or []:
                    if isinstance(item, dict):
                        items.append({"item_id": _int(item.get("item_id")) or 0,
                                      "count": _int(item.get("count")) or 0})
    if not any(_int(one.get("msg_type")) in (MSG_BUY, MSG_REFUSE, MSG_WAREHOUSE, MSG_BASIC_INFO)
               for one in messages):
        return {"status": "error", "code": code,
                "message": "回执里没有任何已知段（31/102/103）—— 参数或账号状态不对",
                "sent": 1}
    return {"status": "success", "code": code,
            "message": (f"买下了：花 {gold_cost} 金币，入库 "
                        + "、".join(f"{item_name(one['item_id']) or one['item_id']}×{one['count']}"
                                    for one in items)
                        + f"；小熊猫要睡 {fmt_duration(sleep_left)}"),
            "sleep_left_ms": sleep_left, "wake_at_ms": now + sleep_left if sleep_left else 0,
            "gold_cost": gold_cost, "items": items, "now_ms": now, "sent": 1}


def refuse_once(token: str | None = None, *, fv: str | int | None = None,
                timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
                now_ms: int | None = None) -> dict:
    """放弃当前搜寻结果（无参数）。服务端同样让它睡一觉。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_REFUSE, {}, token, fv)
    try:
        status, text = _send(PATH_REFUSE, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}", "sent": 1}
    result = parse_buy(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def hire_once(hire_id: int | str = 1, token: str | None = None, *,
              fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """**手动**雇佣（花彩虹币）。自动化里永不调用 —— 见模块头「绝不自动雇佣」。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_HIRE, {"hire_id": hire_id},
                                                         token, fv)
    try:
        status, text = _send(PATH_HIRE, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}", "sent": 1}
    result = parse_hire(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def parse_hire(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """`panda/hire` 回执 → 雇佣多久 / 花多少彩虹币。"""
    now = now_ms if now_ms is not None else _now_ms()
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}", "sent": 1}
    code = _int(document.get("result")) if isinstance(document, dict) else None
    if code is None or code != RESULT_OK:
        note = _message_of(code)
        text_msg = str((document or {}).get("error_msg") or "") if isinstance(document, dict) else ""
        return {"status": "error", "code": code,
                "message": f"服务端返回 {code} {text_msg or note}".strip(), "sent": 1}
    hire_left = 0
    coin_cost = 0
    for one in _messages_of(document):
        kind = _int(one.get("msg_type"))
        if kind == MSG_HIRE and _int(one.get("hire_left_time")) is not None:
            hire_left = max(0, _int(one.get("hire_left_time")) or 0)
        if kind == MSG_BASIC_INFO and _int(one.get("rainbow_coin_cost")) is not None:
            coin_cost = _int(one.get("rainbow_coin_cost")) or 0
    return {"status": "success", "code": code,
            "message": f"雇佣成功：{fmt_duration(hire_left)}，花 {coin_cost} 彩虹币",
            "hire_left_ms": hire_left, "hire_end_ms": now + hire_left if hire_left else 0,
            "rainbow_coin_cost": coin_cost, "now_ms": now, "sent": 1}


def query_once(token: str | None = None, *, fv: str | int | None = None,
               timeout: float = 8.0, use_proxy: bool = False,
               now_ms: int | None = None) -> dict:
    """只问一次状态（`panda/query`，只读）。**不靠它拿报价** —— 客户端 INFO 里没有 items。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_QUERY, {}, token, fv)
    try:
        status, text = _send(PATH_QUERY, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}", "sent": 1}
    result = parse_snapshot(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


# ============================================================================
# 四、一轮自动化：有结果就买 → 没结果就找 + 买
# ============================================================================

def auto_run(token: str | None = None, *, fv: str | int | None = None,
             watch: dict | None = None, timeout: float = DEFAULT_TIMEOUT,
             use_proxy: bool = False, sleep: float = DEFAULT_SLEEP,
             path: Path | str | None = None, now_ms: int | None = None,
             offers: list[dict] | None = None) -> dict:
    """跑一轮：拉全景 → 判状态 →（有结果）买 /（没结果）找 + 买。

    边界（每一条都对应一次实测）：

    * 总开关关着 → **一条写请求都不发**（状态照样刷新落盘）；
    * 没雇佣 → 不发 find（服务端会拒），提示先手动雇佣；
    * 睡觉中 → 不发 find（20047），只记醒来时刻；
    * 有结果但拿不到报价（在游戏里找的，本地没存 items）→ 不发 buy（`only_id` 不知道）；
    * 买之前先用 `plan_buy()` 挡掉超限价 / 金币不够的档 —— 挡完一个不剩就一条都不发；
    * find 回来没有报价（物品不能找）→ 记 `no_offer_at`，30 分钟内不再重试。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    now = now_ms if now_ms is not None else _now_ms()
    watch = watch if isinstance(watch, dict) else load_watch()
    known = state_of(path)
    max_coin = int(watch.get("max_coin") or 0)

    snap = fetch_snapshot(token, fv=fv, timeout=timeout, use_proxy=use_proxy, now_ms=now)
    if snap.get("status") != "success":
        return _finish({"status": "error", "message": str(snap.get("message") or "拉全景失败"),
                        "info": snap.get("info") or {}, "offers": [], "sent": 1},
                       path=path, watch=watch)

    info = dict(snap.get("info") or {})
    gold = snap.get("gold")
    sent = 1
    offers = list(offers or [])
    found = bought = None
    errors: list[str] = []

    def done(status: str, message: str, **extra) -> dict:
        payload = {"status": status, "message": message, "info": info,
                   "offers": offers, "found": found, "bought": bought,
                   "gold": gold, "level": snap.get("level"),
                   "sent": sent, "errors": errors,
                   "watch": _watch_brief(watch)}
        payload.update(extra)
        return _finish(payload, path=path, watch=watch)

    if not watch.get("enabled"):
        # 名单文件里的总开关（自动化的死开关）：一条写请求都不发，只把状态刷新落盘。
        # ⚠ 手动按钮（`_run_farm_panda`）会把它强制打开 —— 人点了就是明确授权。
        return done("skipped", "`panda_watch.json` 的总开关关着 —— 只刷新状态，一条写请求都不发")
    if not info.get("hired"):
        return done("skipped", "还没雇佣小熊猫 —— 先手动雇佣（页面「雇佣 1 天」或 --hire 1）")
    if info.get("sleeping"):
        return done("skipped", f"小熊猫睡觉中，还要 {fmt_duration(info.get('sleep_left_ms'))}"
                               f"（{fmt_clock(info.get('wake_at_ms'))} 醒）")

    # ---- 有结果：先买 ----
    if info.get("has_result"):
        if not watch.get("auto_buy"):
            return done("skipped", "有搜寻结果，但「自动购买」关着 —— 等它过期或手动买")
        if not offers:
            # 只有「自己这一轮刚 find 出来的结果」才带 items；在游戏里找的拿不到档位 id
            if int(known.get("result_deadline_ms") or 0) == int(info.get("result_deadline_ms") or 0):
                offers = [dict(one) for one in (known.get("offers") or [])]
        if not offers:
            return done("skipped", "有搜寻结果，但本地没有报价（在游戏里找的？）—— "
                                   "买不了：`buy` 要用那一档的 `id`。可以点「放弃结果」再让它重找")
        decision = plan_buy(offers, max_coin=max_coin, gold=gold)
        if decision["pick"] is None:
            return done("skipped", f"有结果但不买：{decision['reason']}", pick=decision)
        one = buy_once(decision["pick"]["id"], token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, now_ms=now)
        sent += 1
        if one.get("status") != "success":
            errors.append(str(one.get("message") or "购买失败"))
            return done("error", errors[-1], pick=decision)
        bought = _buy_record(one, decision["pick"], now)
        info = _info_after_buy(info, one, now)
        return done("success", f"买了 {bought['count']} 件（{bought['coin']} 金币）；"
                               f"小熊猫要睡到 {fmt_clock(info.get('wake_at_ms'))}",
                    pick=decision)

    # ---- 没结果：找 ----
    if not watch.get("auto_find"):
        return done("skipped", "可以寻找，但「自动寻找」关着")
    target = target_item(watch)
    if not target:
        return done("skipped", "名单是空的 —— 先选一件要找的物品（页面「设为要找的物品」）")
    blocked = int(known.get("no_offer_at_ms") or 0)
    if blocked and now - blocked < 30 * 60_000:
        return done("skipped", f"上次找 {item_label(known.get('target_item_id') or target)} "
                               f"没有报价，{fmt_duration(30 * 60_000 - (now - blocked))}后再试")
    one = find_once(target, token, fv=fv, timeout=timeout, use_proxy=use_proxy, now_ms=now)
    sent += 1
    if one.get("status") != "success" and one.get("status") != "skipped":
        errors.append(str(one.get("message") or "寻找失败"))
        # 20047 说明它在睡（我们判错了）→ 把睡 2 小时记下来，下一轮别再来
        if _int(one.get("code")) == 20047:
            info = dict(info, sleeping=True, sleep_left_ms=7200000,
                        wake_at_ms=now + 7200000, can_find=False)
        return done("error", errors[-1], target_item_id=target)
    offers = list(one.get("offers") or [])
    if not offers:
        return done("skipped", f"找 {item_label(target)} 没拿到报价 —— 30 分钟后再试",
                    target_item_id=target, no_offer_at_ms=now)
    found = {"item_id": target, "name": item_name(target), "count": len(offers),
             "offers": offers, "at": _now(), "deadline_ms": one.get("deadline_ms")}
    info = dict(info, has_result=True, can_find=False,
                result_deadline_ms=one.get("deadline_ms") or 0,
                result_left_ms=max(0, (one.get("deadline_ms") or 0) - now))

    if not watch.get("auto_buy"):
        return done("success", f"找到 {len(offers)} 档报价（最多 {offers[0]['count']} 件）；"
                               f"「自动购买」关着，等你自己挑", target_item_id=target)

    decision = plan_buy(offers, max_coin=max_coin, gold=gold)
    if decision["pick"] is None:
        return done("skipped", f"找到了但没买：{decision['reason']}",
                    target_item_id=target, pick=decision)
    one = buy_once(decision["pick"]["id"], token, fv=fv, timeout=timeout,
                   use_proxy=use_proxy, now_ms=now)
    sent += 1
    if one.get("status") != "success":
        errors.append(str(one.get("message") or "购买失败"))
        return done("error", errors[-1], target_item_id=target, pick=decision)
    bought = _buy_record(one, decision["pick"], now)
    info = _info_after_buy(info, one, now)
    return done("success", f"找 {item_label(target)} → 买下 {bought['count']} 件"
                           f"（{bought['coin']} 金币，{bought['unit']} 金币一件）；"
                           f"小熊猫要睡到 {fmt_clock(info.get('wake_at_ms'))}",
                target_item_id=target, pick=decision)


def _buy_record(one: dict, pick: dict, now_ms: int) -> dict:
    return {"id": pick["id"], "item_id": pick["item_id"], "name": pick["name"],
            "count": pick["count"], "coin": one.get("gold_cost") or pick["coin"],
            "unit": pick["unit"], "at": _now(),
            "sleep_left_ms": one.get("sleep_left_ms") or 0,
            "wake_at_ms": one.get("wake_at_ms") or 0,
            "items": one.get("items") or [], "message": one.get("message")}


def _info_after_buy(info: dict, one: dict, now_ms: int) -> dict:
    """买完立刻更新本地状态：结果没了、开始睡（**不等下一次全景**）。"""
    sleep_left = int(one.get("sleep_left_ms") or 0)
    fresh = dict(info)
    fresh.update({"has_result": False, "result_deadline_ms": 0, "result_left_ms": 0,
                  "can_find": False, "sleeping": sleep_left > 0,
                  "sleep_left_ms": sleep_left,
                  "wake_at_ms": now_ms + sleep_left if sleep_left else 0})
    return fresh


def _watch_brief(watch: dict) -> dict:
    return {"enabled": bool(watch.get("enabled")),
            "auto_find": bool(watch.get("auto_find")),
            "auto_buy": bool(watch.get("auto_buy")),
            "max_coin": int(watch.get("max_coin") or 0),
            "target_item_id": int(target_item(watch) or 0),
            "items": [entry["item_id"] for entry in watch.get("items") or []]}


def _finish(payload: dict, *, path: Path | str | None, watch: dict) -> dict:
    """统一收尾：落盘 + 返回（`saved` 里是真正写进去的那份）。"""
    payload.setdefault("offers", [])
    payload.setdefault("errors", [])
    payload["target_item_id"] = int(payload.get("target_item_id")
                                    or target_item(watch) or 0)
    payload["saved"] = save(payload, path=path)
    return payload


# ============================================================================
# 五、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def segment_from_document(document: object, *, now_ms: int | None = None) -> dict:
    """一份全景 → 熊猫判据（`info`，来自 `msg_type=29`）。

    状态本来就在 panorama 里（`hire_left_time` / `sleep_left_time` /
    `findItemLeftTime` / `panda_card_left_count`），但以前只有跑一轮才落盘 →
    在游戏里手动雇佣 / 买完之后点「⟳ 获取最新数据」，页面还是「未雇佣 / 睡觉中」。
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    messages = _messages_of(document)
    raw = next((m for m in messages if _int(m.get("msg_type")) == MSG_INFO), None)
    if not isinstance(raw, dict):
        return {}
    return {"info": shape_info(raw, now)}


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把最新全景里的熊猫状态同步进 `farm_panda` 段（**不发包**）。

    边界：

    * `checked_at` 保持原值（`_probe_panda` 在「未雇佣」时靠它算 10 分钟兜底扫）；
    * `offers` **跟着 `has_result` 走**：新状态说没有结果（`findItemLeftTime=-2`
      或已过期）就把旧报价清掉 —— 那些 `only_id` 已经买不了了，留着会让探针
      以为「有结果待买」却发不出请求；反过来，有结果但本地没有报价，就保持原样
      （报价只能来自 `panda/find` 的 msg_type=32，全景里没有）。
    * `bought` / `hired` 记录原样保留（历史动作）。
    """
    fresh = segment_from_document(document)
    if not fresh:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_panda")
    old = old if isinstance(old, dict) else {}
    stamp = now or _now()
    # 指纹认**原始 msg_type=29**，不认 shape_info 的结果：后者含
    # `sleep_left_ms` / `result_left_ms` / `at_ms` 这些按「现在」算的相对量，
    # 同一份报文隔一分钟再同步就全变了 → 每拍重写状态文件。
    raw = next((m for m in _messages_of(document)
                if _int(m.get("msg_type")) == MSG_INFO), None)
    fingerprint = json.dumps(raw, ensure_ascii=False, sort_keys=True)
    if old.get("fingerprint") == fingerprint:
        return old
    segment = dict(old)
    segment["info"] = fresh["info"]
    segment["fingerprint"] = fingerprint
    segment["info_at"] = stamp
    segment["synced_at"] = stamp
    segment["data_source"] = "panorama"
    if not fresh["info"].get("has_result"):
        segment["offers"] = []           # 结果没了/过期了，旧报价不能再拿来买
    segment.setdefault("checked_at", stamp)
    state["farm_panda"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return segment


def state_of(path: Path | str | None = None) -> dict:
    segment = checkin_mod.load_state(path).get("farm_panda")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """写进 `checkin_state.json` 的 `farm_panda` 段（读-改-写、原子写）。"""
    state = checkin_mod.load_state(path)
    segment = {key: value for key, value in result.items() if key != "saved"}
    segment["checked_at"] = _now()
    state["farm_panda"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（操作行 / CLI）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过熊猫侦探社（点一次「查侦探社」即可）"
    info = segment.get("info") or {}
    bits = []
    if not info.get("hired"):
        bits.append("未雇佣")
    elif info.get("sleeping"):
        bits.append(f"睡觉中（{fmt_duration(info.get('sleep_left_ms'))}后醒）")
    elif info.get("has_result"):
        bits.append(f"有结果待买（{len(segment.get('offers') or [])} 档）")
    else:
        bits.append("可以寻找")
    target = segment.get("target_item_id") or 0
    if target:
        bits.append(f"目标 {item_name(target) or target}")
    if segment.get("bought"):
        one = segment["bought"]
        bits.append(f"上次买 {one.get('count')} 件 / {one.get('coin')} 金币")
    bits.append(f"更新于 {segment.get('checked_at') or '—'}")
    return "｜".join(bits)


def offer_rows(segment: dict | None = None) -> list[dict]:
    """页面用：一档报价一行，标出「会买这一档」。"""
    segment = segment if isinstance(segment, dict) else state_of()
    offers = segment.get("offers") or []
    decision = segment.get("pick") if isinstance(segment.get("pick"), dict) else {}
    pick_id = _int((decision.get("pick") or {}).get("id")) if decision else None
    rows = []
    for index, one in enumerate(offers, start=1):
        rows.append({"index": index, "id": one.get("id"),
                     "item": item_label(one.get("item_id")),
                     "count": one.get("count"), "coin": one.get("coin"),
                     "unit": one.get("unit"),
                     "best": "会买这档" if pick_id and one.get("id") == pick_id else
                             ("数量最多" if index == 1 else "")})
    return rows


def watch_rows(watch: dict | None = None) -> list[dict]:
    watch = watch if isinstance(watch, dict) else load_watch()
    target = target_item(watch)
    return [{"item_id": entry["item_id"], "name": entry["name"],
             "target": entry["item_id"] == target} for entry in watch.get("items") or []]


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 panorama」展示条目（**不发包**，签名真算）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                        token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"全景（只读，读 msg_type=29 熊猫状态）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(
                PATH_PANORAMA, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_PANORAMA, params).replace(token, masked)}


def hire_request(hire_id: int | str = 1, token: str | None = None, *,
                 fv: str | int | None = None, ts: int | None = None) -> dict:
    """造一条「执行时那一条 `panda/hire`」展示条目（**不发包**，签名真算）。

    为什么要单独一个函数：操作层的结构性自检禁止 `_prepare_*` 里出现
    `build_signed_body`（预演路径不能自己拼请求），所以请求拼装归模块所有。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    hire_id = _int(hire_id) or 1
    body, params, used_ts = lover_api.build_signed_body(PATH_HIRE, {"hire_id": hire_id},
                                                        token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"雇佣 hire_id={hire_id}（花 "
                     f"{HIRE_COSTS.get(hire_id, 0)} 彩虹币 / "
                     f"{HIRE_DAYS.get(hire_id, 0)} 天）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(PATH_HIRE, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_HIRE, params).replace(token, masked)}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ============================================================================
# 六、自检（不发真包、不碰真账号文件）
# ============================================================================

def selftest() -> int:
    import tempfile

    # 自检要临时替换这两个模块级钩子（假传输 / 临时名单路径），用完必须还原
    global TRANSPORT, WATCH_PATH_OVERRIDE

    passed = failed = 0

    def check(name: str, condition: object, detail: str = "") -> None:
        nonlocal passed, failed
        if condition:
            passed += 1
            print(f"  ✓ {name}")
        else:
            failed += 1
            print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))

    print("== 熊猫：签名回归（234 雇佣 / 256 寻找 / 313 购买）==")
    from lover_sig import calculate_sig
    for sample in CAPTURES:
        params = dict(sample["params"])
        params.update({"access_token": TOKEN, "fv": 3091, "ts": sample["ts"]})
        got = calculate_sig("POST", sample["path"], params)
        check(f"{sample['note']} 的 sig 1:1 复现", got == sample["sig"],
              f"算出 {got}，抓包 {sample['sig']}")

    # 预演里的那一条 `panda/hire` 由 `hire_request()` 造（操作层的结构性自检不允许
    # `_prepare_*` 自己拼请求）—— 所以它必须与抓包逐字一致，否则预演展示的签名是假的。
    sample = CAPTURES[0]
    hire_preview = hire_request(1, TOKEN, fv=3091, ts=sample["ts"])
    check("hire_request 与 234 抓包同一条签名（预演展示的不是编的）",
          f"sig={sample['sig']}" in hire_preview["body"]
          and "hire_id=1" in hire_preview["body"],
          hire_preview["body"][:120])
    check("hire_request 的标题写明花 15 彩虹币 / 1 天",
          "15 彩虹币" in hire_preview["label"] and "1 天" in hire_preview["label"],
          hire_preview["label"])

    print("== 熊猫：解析状态（买完 x6 的真实全景）==")
    now = 1792466514959
    snap = parse_snapshot(200, json.dumps(FIXTURE_SNAPSHOT, ensure_ascii=False), now_ms=now)
    check("解析成功", snap["status"] == "success", snap.get("message"))
    info = snap["info"]
    check("已雇佣（hire_left_time 还有 23 时 48 分）",
          info["hired"] and info["hire_left_ms"] == 85712096, str(info))
    check("雇佣到期 = 快照时刻 + hire_left_time",
          info["hire_end_ms"] == now + 85712096, str(info["hire_end_ms"]))
    check("睡觉中，醒来 = 快照时刻 + sleep_left_time",
          info["sleeping"] and info["wake_at_ms"] == now + 6563755, str(info["wake_at_ms"]))
    check("findItemLeftTime=-2 → 没有待买结果、不能马上找",
          (not info["has_result"]) and (not info["can_find"]), str(info))
    check("睡觉时 can_find 一定为 False", info["can_find"] is False)
    check("数值字段都是 int（落盘后不会变成字符串）",
          all(isinstance(info[key], int) for key in
              ("hire_left_ms", "sleep_left_ms", "wake_at_ms", "result_deadline_ms")))

    wake = shape_info({"hire_count": 1, "hire_left_time": 3600_000, "sleep_left_time": 0,
                       "findItemLeftTime": now + 7200_000, "panda_card_left_count": 0}, now)
    check("醒着 + 有结果 → has_result，且结果剩 2 小时",
          wake["has_result"] and wake["result_left_ms"] == 7200_000, str(wake))
    check("醒着 + 有结果 → 不能立刻再找（得先买或放弃）", wake["can_find"] is False)
    check("睡觉时不置 can_find",
          shape_info({"hire_left_time": 1000, "sleep_left_time": 5}, now)["can_find"] is False)

    check("没有 msg_type=29 → success + 未雇佣（不当成错误）",
          parse_snapshot(200, '{"result":1,"messages":[]}', now_ms=now)["info"]["hired"] is False)
    check("服务端 result≠1 且无熊猫段 → error",
          parse_snapshot(200, '{"result":170}', now_ms=now)["status"] == "error")
    check("响应不是 JSON → error，不抛异常",
          parse_snapshot(200, "<html>", now_ms=now)["status"] == "error")

    print("== 熊猫：报价与挑档（买数量最多那档）==")
    find_now = 1792465842028                       # 256 抓包的 op_time
    found = parse_find(200, json.dumps(FIXTURE_FIND, ensure_ascii=False), now_ms=find_now)
    check("寻找成功、三档报价", found["status"] == "success" and len(found["offers"]) == 3,
          str(found))
    check("报价按数量降序（6 / 4 / 2）",
          [one["count"] for one in found["offers"]] == [6, 4, 2],
          str([one["count"] for one in found["offers"]]))
    check("单价算出来了（49/6 ≈ 8.17）", found["offers"][0]["unit"] == 8.17,
          str(found["offers"][0]))
    check("结果截止时刻 = 抓包里的 findItemLeftTime",
          found["deadline_ms"] == 1792476642029, str(found.get("deadline_ms")))
    check("结果有效期 3 小时（findItemLeftTime − op_time = 10 800 000 ms）",
          (found["deadline_ms"] - find_now) in (10_800_000, 10_800_001),
          str(found["deadline_ms"] - find_now))

    pick = plan_buy(found["offers"], max_coin=0, gold=72974)
    check("默认挑数量最多的那档（x6 / 49 金币）",
          pick["pick"]["count"] == 6 and pick["pick"]["coin"] == 49, str(pick))
    cheap = plan_buy(found["offers"], max_coin=40, gold=72974)
    check("限价 40 → 退到 x4 那档（37 金币）",
          cheap["pick"]["count"] == 4 and cheap["pick"]["coin"] == 37, str(cheap))
    poor = plan_buy(found["offers"], max_coin=0, gold=30)
    check("金币 30 → 只能买 x2（20 金币）",
          poor["pick"]["count"] == 2 and poor["pick"]["coin"] == 20, str(poor))
    broke = plan_buy(found["offers"], max_coin=0, gold=5)
    check("金币 5 → 一档都买不了，且说明原因",
          broke["pick"] is None and "金币不够" in broke["reason"], str(broke))
    capped = plan_buy(found["offers"], max_coin=10, gold=9999)
    check("限价 10 → 一档都买不了，原因是超限价",
          capped["pick"] is None and "限价" in capped["reason"], str(capped))
    check("乱序报价也按数量挑最大（服务端顺序不定）",
          plan_buy([{"id": 3, "item_id": 1, "count": 2, "coin": 10},
                    {"id": 1, "item_id": 1, "count": 9, "coin": 80},
                    {"id": 2, "item_id": 1, "count": 5, "coin": 30}])["pick"]["id"] == 1)
    check("空报价 → 不挑、不给理由编造", plan_buy([])["pick"] is None)

    print("== 熊猫：写接口回执 ==")
    bought = parse_buy(200, json.dumps(FIXTURE_BUY, ensure_ascii=False), now_ms=now)
    check("购买成功：睡 2 小时", bought["status"] == "success"
          and bought["sleep_left_ms"] == 7_200_000, str(bought))
    check("购买成功：花 49 金币", bought["gold_cost"] == 49, str(bought.get("gold_cost")))
    check("购买成功：入库 x6（从 102 段读，不按报价猜）",
          bought["items"] == [{"item_id": 901007, "count": 6}], str(bought["items"]))
    check("购买回执的文案含睡觉时长与入库件数",
          "2 时" in bought["message"] and "×6" in bought["message"], bought["message"])
    sleep = parse_find(200, FIXTURE_SLEEP, now_ms=now)
    check("20047 → error，且人话是「正在睡觉」",
          sleep["status"] == "error" and "睡觉" in sleep["message"], sleep["message"])
    hired = parse_hire(200, json.dumps(FIXTURE_HIRE, ensure_ascii=False), now_ms=now)
    check("雇佣成功：24 小时 / 15 彩虹币",
          hired["hire_left_ms"] == 86_400_000 and hired["rainbow_coin_cost"] == 15, str(hired))
    refused = parse_buy(200, '{"result":1,"messages":[{"msg_type":33,'
                            '"sleep_left_time":7200000}]}', now_ms=now)
    check("放弃回执也读 sleep_left_time（同样要睡）",
          refused["status"] == "success" and refused["sleep_left_ms"] == 7_200_000, str(refused))

    print("== 熊猫：可寻找物品（全表口径）==")
    items = findable_items(level=70, stock={901005: 2})
    ids = {one["item_id"] for one in items}
    by_id = {one["item_id"]: one for one in items}
    check("列表 = 配表全量（400 件以上）", len(items) > 400, str(len(items)))
    check("旧口径漏掉的绑定工具现在都在（901004/901005/901006）",
          {901004, 901005, 901006} <= ids, str(sorted({901004, 901005, 901006} - ids)))
    check("旧口径漏掉的绑定道具也在（903010~903018 / 906001）",
          {903010, 903018, 906001} <= ids, str(sorted({903010, 903018, 906001} - ids)))
    check("电锯 905005 / 电锤 905006（type=900 以前被剔）在",
          905005 in ids and 905006 in ids, "")
    check("非 1/2 类也在（鱼 301001 / 木材 305001 / 家具 401001 / 素材 801001）",
          {301001, 305001, 401001, 801001} <= ids,
          str(sorted({301001, 305001, 401001, 801001} - ids)))
    check("绑定园艺刀 901007 在列表里（游戏漏登记，能搜）", 901007 in ids)
    check("等级不再当过滤条件（level=1 与 level=70 一样长）",
          len(findable_items(level=1)) == len(items), str(len(findable_items(level=1))))
    check("要按等级筛得显式 only_unlocked=True（只数变小）",
          len(findable_items(level=1, only_unlocked=True)) < len(items),
          str(len(findable_items(level=1, only_unlocked=True))))
    check("0 库存的物品也列（不按仓里有几件筛）",
          by_id[901007]["stock"] == 0 and by_id[201001]["stock"] == 0, "")
    check("有库存就写进 label（〔2件〕）", "〔2件〕" in by_id[901005]["label"],
          by_id[901005]["label"])
    check("label 带分类前缀与 id（仓库·绑定斧头（901005））",
          by_id[901005]["label"].startswith("仓库·绑定斧头（901005）"),
          by_id[901005]["label"])
    check("没有 category 的 801/802 归「素材」",
          by_id[801001]["category"] == 0 and by_id[802001]["category_label"] == "素材",
          f"{by_id[801001]['category_label']}/{by_id[802001]['category_label']}")
    check("bound 标出来（绑定斧头 True / 斧头 False）",
          by_id[901005]["bound"] is True and by_id[901002]["bound"] is False, "")

    print("== 熊猫：名单归一化 ==")
    watch = normalize_watch({"items": [{"item_id": 901007}, {"item_id": "901007"},
                                       {"item_id": 201001, "name": "小麦"}, {"item_id": "x"}],
                             "target_item_id": 201001, "max_coin": -5})
    check("去重保序 + 名字回填",
          [one["item_id"] for one in watch["items"]] == [901007, 201001],
          str(watch["items"]))
    check("max_coin 负数夹到 0", watch["max_coin"] == 0, str(watch["max_coin"]))
    check("目标在名单里 → 保留", watch["target_item_id"] == 201001)
    check("目标不在名单里 → 退回第一个",
          normalize_watch({"items": [{"item_id": 201002}],
                           "target_item_id": 999999})["target_item_id"] == 201002)
    check("空名单 → 目标 0（不自动找）",
          normalize_watch({})["target_item_id"] == 0)
    check("target_item() 与名单第一个一致",
          target_item(watch) == 201001 and target_item({"items": []}) == 0)

    print("== 熊猫：一轮自动化 ==")
    real_transport = TRANSPORT
    real_watch_path = WATCH_PATH_OVERRIDE
    real_state_path = checkin_mod.STATE_PATH_OVERRIDE
    calls: list[str] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            watch_file = Path(tmp) / "panda_watch.json"
            state_file = Path(tmp) / "checkin_state.json"
            WATCH_PATH_OVERRIDE = watch_file
            checkin_mod.STATE_PATH_OVERRIDE = state_file
            base_watch = {"enabled": True, "auto_find": True, "auto_buy": True,
                          "max_coin": 0, "target_item_id": 901007,
                          "items": [{"item_id": 901007, "name": "园艺刀"}]}

            def respond(snapshot_doc: dict, find_doc: dict | None = None,
                        buy_doc: dict | None = None):
                def sender(endpoint: str, body: str, **kwargs):
                    calls.append(endpoint)
                    if endpoint == PATH_PANORAMA:
                        return 200, json.dumps(snapshot_doc, ensure_ascii=False)
                    if endpoint == PATH_FIND:
                        return 200, json.dumps(find_doc or FIXTURE_FIND, ensure_ascii=False)
                    if endpoint == PATH_BUY:
                        return 200, json.dumps(buy_doc or FIXTURE_BUY, ensure_ascii=False)
                    return 200, '{"result":1,"messages":[]}'
                return sender

            # 1) 未雇佣
            calls.clear()
            TRANSPORT = respond({"result": 1, "messages": [
                {"msg_type": 29, "hire_count": 0, "hire_left_time": 0,
                 "sleep_left_time": 0, "findItemLeftTime": -2,
                 "panda_card_left_count": 0}]})
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("未雇佣 → skipped，且只发了 panorama 一条",
                  out["status"] == "skipped" and calls == [PATH_PANORAMA], str(calls))
            check("未雇佣的提示指向手动雇佣", "雇佣" in out["message"], out["message"])

            # 2) 总开关关
            calls.clear()
            TRANSPORT = respond(FIXTURE_SNAPSHOT)
            off = auto_run("fake-token", fv="3091",
                           watch=dict(base_watch, enabled=False), sleep=0, now_ms=now)
            check("总开关关 → skipped，0 条写请求", off["status"] == "skipped"
                  and PATH_FIND not in calls and PATH_BUY not in calls, str(calls))
            check("总开关关的提示点名是 panda_watch.json（不是「睡觉中」那种巧合跳过）",
                  "总开关" in off["message"], off["message"])

            # 3) 睡觉中
            calls.clear()
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("睡觉中 → skipped，不发 find", out["status"] == "skipped"
                  and calls == [PATH_PANORAMA], str(calls))
            check("睡觉中的提示带剩余时间与醒来时刻",
                  "睡" in out["message"] and "醒" in out["message"], out["message"])
            check("睡觉状态落盘（wake_at_ms 记下来）",
                  state_of()["info"]["wake_at_ms"] == now + 6563755,
                  str(state_of().get("info")))

            # 4) 可寻找 → find + buy（挑 x6）
            calls.clear()
            awake = {"result": 1, "messages": [
                {"msg_type": 29, "hire_count": 1, "hire_left_time": 85712096,
                 "sleep_left_time": 0, "findItemLeftTime": -2,
                 "panda_card_left_count": 0},
                {"msg_type": 2, "name": "农场", "level": 70, "gold_coin": 72974}]}
            TRANSPORT = respond(awake)
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("醒着 + 有目标 → 先 find 再 buy（共 3 条请求）",
                  calls == [PATH_PANORAMA, PATH_FIND, PATH_BUY] and out["status"] == "success",
                  f"{calls} / {out['status']}")
            check("买的是数量最多那档（only_id=165449460 / 6 件）",
                  out["bought"]["id"] == 165449460 and out["bought"]["count"] == 6,
                  str(out.get("bought")))
            check("买完立刻记睡觉（不用等下一次全景）",
                  out["info"]["sleeping"] and out["info"]["wake_at_ms"] == now + 7_200_000,
                  str(out["info"].get("wake_at_ms")))
            check("找过的目标记进落盘（页面能显示找的是哪件）",
                  state_of().get("target_item_id") == 901007, str(state_of().get("target_item_id")))

            # 5) 有结果（上次找完没买）→ 直接买，不再 find
            calls.clear()
            pending = {"result": 1, "messages": [
                {"msg_type": 29, "hire_count": 1, "hire_left_time": 85712096,
                 "sleep_left_time": 0, "findItemLeftTime": now + 5_400_000,
                 "panda_card_left_count": 0},
                {"msg_type": 2, "name": "农场", "level": 70, "gold_coin": 72974}]}
            checkin_mod.save_state({"farm_panda": {
                "info": {"has_result": True}, "result_deadline_ms": now + 5_400_000,
                "offers": offers_of(FIXTURE_FIND["messages"][0]["items"])}}, state_file)
            TRANSPORT = respond(pending)
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("有结果 → 只买不找（2 条请求）",
                  calls == [PATH_PANORAMA, PATH_BUY] and out["status"] == "success", str(calls))

            # 6) 有结果但本地没报价（在游戏里找的）
            calls.clear()
            checkin_mod.save_state({"farm_panda": {"info": {}, "offers": []}}, state_file)
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("有结果但没报价 → 不发 buy，提示去放弃 / 等过期",
                  calls == [PATH_PANORAMA] and out["status"] == "skipped"
                  and "报价" in out["message"], f"{calls} / {out['message']}")

            # 7) 自动购买关 → 只找不买
            calls.clear()
            checkin_mod.save_state({}, state_file)
            TRANSPORT = respond(awake)
            out = auto_run("fake-token", fv="3091",
                           watch=dict(base_watch, auto_buy=False), sleep=0, now_ms=now)
            check("自动购买关 → 只 find，不 buy",
                  calls == [PATH_PANORAMA, PATH_FIND] and "自动购买" in out["message"],
                  f"{calls} / {out['message']}")

            # 8) 自动寻找关 → 什么都不发
            calls.clear()
            out = auto_run("fake-token", fv="3091",
                           watch=dict(base_watch, auto_find=False), sleep=0, now_ms=now)
            check("自动寻找关 → 只刷新状态",
                  calls == [PATH_PANORAMA] and "自动寻找" in out["message"],
                  f"{calls} / {out['message']}")

            # 9) 目标为空 → 不找
            calls.clear()
            out = auto_run("fake-token", fv="3091",
                           watch=dict(base_watch, target_item_id=0, items=[]),
                           sleep=0, now_ms=now)
            check("名单空 → 不找、只提示选物品",
                  calls == [PATH_PANORAMA] and "名单" in out["message"], out["message"])

            # 10) find 回 20047（判错了，它在睡）→ 记 2 小时
            calls.clear()
            TRANSPORT = respond(awake, find_doc={"result": 20047,
                                                 "error_msg": "小熊猫正在睡觉"})
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("find 回 20047 → error，并把睡觉记进状态",
                  out["status"] == "error" and out["info"]["sleeping"]
                  and out["info"]["wake_at_ms"] == now + 7_200_000,
                  str(out["info"].get("wake_at_ms")))

            # 11) find 没报价 → 不买，记 no_offer_at（30 分钟内不再试）
            calls.clear()
            TRANSPORT = respond(awake, find_doc={"result": 1, "messages": [
                {"msg_type": 32, "findItemLeftTime": -1, "items": []}]})
            out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0, now_ms=now)
            check("find 无报价 → skipped、不买",
                  out["status"] == "skipped" and PATH_BUY not in calls, str(calls))
            check("记下 no_offer_at_ms（30 分钟内不重试）",
                  state_of().get("no_offer_at_ms") == now, str(state_of().get("no_offer_at_ms")))
            calls.clear()
            again_out = auto_run("fake-token", fv="3091", watch=base_watch, sleep=0,
                                 now_ms=now + 60_000)
            check("冷却期内再来一轮 → 只读全景，不再 find",
                  calls == [PATH_PANORAMA] and "没有报价" in again_out["message"],
                  f"{calls} / {again_out['message']}")

            # 12) 限价挡住全部 → 找到但不买
            calls.clear()
            TRANSPORT = respond(awake)
            out = auto_run("fake-token", fv="3091",
                           watch=dict(base_watch, max_coin=10), sleep=0, now_ms=now)
            check("限价 10 → 找到了也不买（不发 buy）",
                  PATH_FIND in calls and PATH_BUY not in calls
                  and out["status"] == "skipped", f"{calls} / {out['message']}")
    finally:
        TRANSPORT = real_transport
        WATCH_PATH_OVERRIDE = real_watch_path
        checkin_mod.STATE_PATH_OVERRIDE = real_state_path

    print("== 熊猫：页面文案 ==")
    check("describe 空状态", "还没查过" in describe({}))
    text = describe({"info": {"hired": True, "sleeping": True, "sleep_left_ms": 7_200_000},
                     "target_item_id": 901007, "checked_at": "2026-10-20 11:20:00"})
    check("describe 写睡觉剩余与目标", "睡" in text and "园艺刀" in text, text)
    rows = offer_rows({"offers": offers_of(FIXTURE_FIND["messages"][0]["items"]),
                       "pick": {"pick": {"id": 165449460}}})
    check("报价表第一行标「会买这档」/「数量最多」",
          rows[0]["count"] == 6 and "会买" in rows[0]["best"], str(rows[0]))
    check("watch_rows 标出当前目标",
          watch_rows({"items": [{"item_id": 901007, "name": "园艺刀"}],
                      "target_item_id": 901007})[0]["target"] is True)
    check("fmt_duration：2 小时 / 90 秒 / 1 时 49 分",
          fmt_duration(7_200_000) == "2 时" and fmt_duration(90_000) == "1 分 30 秒"
          and fmt_duration(6_540_000) == "1 时 49 分",
          f"{fmt_duration(7_200_000)} / {fmt_duration(90_000)} / {fmt_duration(6_540_000)}")

    print("== 熊猫：判据只留一份（从快照同步，2026-10-25）==")
    now_sync = int(time.time() * 1000)
    with tempfile.TemporaryDirectory() as tmp_sync_dir:
        sync_state = Path(tmp_sync_dir) / "checkin_state.json"
        from_doc = segment_from_document(FIXTURE_SNAPSHOT, now_ms=now_sync)
        check("从全景重建 info（hired / 雇佣剩余都读出来了）",
              bool(from_doc.get("info")) and "hired" in from_doc["info"],
              str(list(from_doc.get("info") or {})))
        check("没有 msg_type=29 的全景 → 返回空（不覆盖已有状态）",
              segment_from_document({"result": 1, "messages": [{"msg_type": 3}]}) == {})
        checkin_mod.save_state({"version": 1,
                                "farm_panda": {"checked_at": "2026-10-24 09:00:00",
                                               "info": {"hired": False},
                                               "offers": [{"id": 1}],
                                               "bought": {"count": 6}}},
                               sync_state)
        synced = sync_snapshot(FIXTURE_SNAPSHOT, path=sync_state)
        check("同步后 info 来自全景，checked_at 不动（未雇佣时的 10 分钟兜底靠它）",
              synced.get("info", {}).get("hired") == from_doc["info"].get("hired")
              and synced.get("checked_at") == "2026-10-24 09:00:00",
              f'{synced.get("checked_at")} / {synced.get("info")}')
        check("上一轮购买记录留着（bought 是历史，不是判据）",
              (synced.get("bought") or {}).get("count") == 6)
        check("info 说没有结果 → 旧报价清掉（那些 only_id 已经买不了）",
              (not synced["info"].get("has_result") and not synced.get("offers")),
              str(synced.get("offers")))
        before_text = sync_state.read_text(encoding="utf-8")
        sync_snapshot(FIXTURE_SNAPSHOT, path=sync_state)
        check("同一份数据再同步 → 一个字都不改（指纹认原始 msg_type=29）",
              sync_state.read_text(encoding="utf-8") == before_text)

    print(f"\nfarm_panda 自检：{passed}/{passed + failed} 项通过")
    return 0 if failed == 0 else 1


# ============================================================================
# 七、命令行
# ============================================================================

def main(argv: list[str] | None = None) -> int:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    args = list(argv if argv is not None else sys.argv[1:])
    joined = " ".join(args)
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        segment = state_of()
        if not segment:
            print("还没查过熊猫侦探社。")
            return 0
        print(f"{describe(segment)}\n")
        info = segment.get("info") or {}
        print(f"  雇佣：{'已雇佣' if info.get('hired') else '未雇佣'}"
              f"（剩 {fmt_duration(info.get('hire_left_ms'))}）")
        print(f"  状态：{'睡觉中，' + fmt_clock(info.get('wake_at_ms')) + ' 醒' if info.get('sleeping') else '醒着'}")
        print(f"  结果：{'待买到 ' + fmt_clock(info.get('result_deadline_ms')) if info.get('has_result') else '没有'}")
        for row in offer_rows(segment):
            print(f"  报价 {row['index']}：{row['item']}×{row['count']}｜{row['coin']} 金币"
                  f"（{row['unit']}/件）｜{row['best']}")
        print(f"\n落盘时间：{segment.get('checked_at')}")
        return 0
    if "--watch" in args:
        watch = load_watch()
        print(f"名单文件：{watch_path()}（{'存在' if watch_path().is_file() else '还没建'}）")
        print(f"总开关：{'开' if watch['enabled'] else '关'}｜"
              f"自动寻找：{'开' if watch['auto_find'] else '关'}｜"
              f"自动购买：{'开' if watch['auto_buy'] else '关'}｜"
              f"单档限价：{watch['max_coin'] or '不限'}")
        target = target_item(watch)
        print(f"要找的物品：{item_label(target) if target else '（没选，不会自动寻找）'}")
        for row in watch_rows(watch):
            print(f"  {'★' if row['target'] else '·'} {row['name']}（{row['item_id']}）")
        return 0
    if "--items" in args:
        snap = fetch_snapshot()
        level = snap.get("level") or 0
        stock = snap.get("stock") or {}
        rows = findable_items(level=level, stock=stock)
        print(f"可寻找物品：{len(rows)} 件（全表；等级 {level or '未知'} 只用于展示，不筛）")
        for row in rows:
            print(f"  {row['item_id']} {row['category_label']}｜{row['name']}"
                  f"（Lv{row['level_unlock']}{'｜绑定' if row['bound'] else ''}）"
                  f"｜仓里 {row['stock']}")
        return 0
    if "--check" in args:
        snap = fetch_snapshot()
        if snap["status"] != "success":
            print(snap.get("message") or "拉全景失败")
            return 1
        info = snap["info"]
        print(f"雇佣：{'已雇佣（剩 ' + fmt_duration(info['hire_left_ms']) + '）' if info['hired'] else '未雇佣'}")
        print(f"状态：{'睡觉中（' + fmt_clock(info['wake_at_ms']) + ' 醒）' if info['sleeping'] else '醒着'}")
        print(f"结果：{'待买到 ' + fmt_clock(info['result_deadline_ms']) if info['has_result'] else '没有'}")
        print(f"金币：{snap.get('gold')}｜等级：{snap.get('level')}")
        return 0
    if joined.startswith("--hire"):
        hire_id = 1
        for index, arg in enumerate(args):
            if arg == "--hire" and index + 1 < len(args):
                hire_id = _int(args[index + 1]) or 1
        cost = HIRE_COSTS.get(hire_id, 0)
        print(f"手动雇佣：{HIRE_DAYS.get(hire_id, '?')} 天 / {cost} 彩虹币（会花真彩虹币）")
        result = hire_once(hire_id)
        print(result.get("message") or "雇佣失败")
        return 0 if result.get("status") == "success" else 1
    if "--find" in args:
        index = args.index("--find")
        item_id = _int(args[index + 1]) if index + 1 < len(args) else None
        if not item_id:
            print("用法：--find <item_id>（可先 --items 看有哪些）")
            return 1
        result = find_once(item_id)
        print(result.get("message") or "寻找失败")
        for one in result.get("offers") or []:
            print(f"  x{one['count']}｜{one['coin']} 金币｜id={one['id']}")
        return 0 if result.get("status") in ("success", "skipped") else 1
    if "--buy" in args:
        segment = state_of()
        offers = segment.get("offers") or []
        watch = load_watch()
        decision = plan_buy(offers, max_coin=int(watch.get("max_coin") or 0),
                            gold=(segment.get("gold")))
        if decision["pick"] is None:
            print(decision["reason"])
            return 1
        print(f"买：{decision['pick']['count']} 件 / {decision['pick']['coin']} 金币"
              f"（id={decision['pick']['id']}）")
        result = buy_once(decision["pick"]["id"])
        print(result.get("message") or "购买失败")
        return 0 if result.get("status") == "success" else 1
    if "--refuse" in args:
        result = refuse_once()
        print(result.get("message") or "放弃失败")
        return 0 if result.get("status") == "success" else 1
    if "--run" in args:
        result = auto_run()
        print(result.get("message") or "")
        for line in result.get("errors") or []:
            print(f"  · {line}")
        return 0 if result.get("status") in ("success", "skipped") else 1

    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
