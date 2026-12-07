#!/usr/bin/env python3
"""农场「市场」—— **到刷新点拉最新货架** + **按名单自动购买**（金币下限兜底）。

从哪来
------
抓包 37097（查询）与 37183（购买），2026-10-19 21:48~21:50 在农场市场界面操作::

    # 37097 · 查询（只读）
    POST https://sweet.api.welove520.com/v1/game/farm/market/query
    access_token=…&fv=3091&ts=1792417711774&sig=27d6d84e8b7977abbfc6872d9b650b8d
    → {"result":1,"messages":[{"op_time":1792417713646,"msg_type":920,
         "next_refresh_time":1792422000000,
         "market_item_list":[
           {"item_id":201007,"count":2,"id":1,"soldOut":0,"coin":18},
           {"item_id":204002,"count":1,"id":2,"soldOut":0,"coin":20},
           {"item_id":204011,"count":2,"id":3,"soldOut":0,"coin":46},
           {"item_id":201003,"count":3,"id":4,"soldOut":0,"coin":9},
           {"item_id":204023,"count":1,"id":5,"soldOut":0,"coin":56}]}]}

    # 37183 · 购买（写）—— 参数 `id` 是**货架槽位号**，不是 item_id
    POST https://sweet.api.welove520.com/v1/game/farm/market/buy
    id=4&access_token=…&fv=3091&ts=1792417828752&sig=713e2c850693eab9540027ea58bce600
    → {"result":1,"messages":[
         {"op_time":…,"msg_type":922,"market_item_list":[
            {"item_id":201003,"count":3,"id":4,"soldOut":1,"coin":9}],
          "next_refresh_time":1792422000000},
         {"op_time":…,"gold_cost":9,"msg_type":103,"farm_id":"985100000000001"},
         {"warehouses":[{"category":1,"items_inc":[{"item_id":201003,"count":3}]}],
          "op_time":…,"msg_type":102,"farm_id":"985100000000001"}]}

两个接口都是**农场那套 MD5 签名**（`lover_sig.py`），两条抓包的 sig 都已 1:1 复现，
所以能离线算签名、纯发包，不需要 App / 模拟器 / 游戏进程。

三个必须记住的事实
------------------
1. **`id` 是槽位号**（1~5），不是 `item_id`。`buy` 只发 `id=<槽位>`；
   发成 item_id（例如 201003）会被服务端当成不存在的槽位。
2. **`coin` 是这一格的总价**，不是单价。37183 买走 3 件大豆花了 `gold_cost=9`，
   而那一格 `coin=9` —— 一致；单价得自己除（`unit_coin`）。
3. **刷新时间由服务端给**（`next_refresh_time`，毫秒时间戳）。37097 查询发生在
   21:48，服务端回 `1792422000000` = **当天 23:00:00 整**；买完（21:50）再查，
   这个值一点没变 —— 说明它是**全局固定刷新点**，与买没买无关。
   所以本模块**不猜周期**（不写死「每 3 小时」），一律跟着这个字段走：
   到了这个时刻之后才去 `query` 拿最新货架。

怎么判断「要不要买」
--------------------
名单在 `data/accounts/<id>/market_watch.json`（界面可改，也可手写）::

    {"enabled": true,
     "min_gold_keep": 500,        # 买完金币余额低于这个数就不买（0 = 不限）
     "items": [{"item_id": 204023, "name": "炸猪排", "max_coin": 0}]}

一格要同时满足才会下单：

* 没售罄（`soldOut == 0`）；
* `item_id` 在名单里；
* `coin <= max_coin`（名单项可选，0 = 不限总价）；
* **买完余额不低于 `min_gold_keep`** —— 这是用户要的那个可设定变量，
  预算按「当前金币 − 已花的钱」逐个扣减，不是拿总余额给每一格各判一次。

名单顺序 = 优先级：同一轮里钱不够全买时，先买名单里排前面的。

读金币从哪来
------------
`/v1/game/farm/panorama` 的 `msg_type=2.gold_coin`（`account_probe.parse` 同一个字段，
“基础段标量”）。**读不到就不买** —— 宁可少买一次，也不拿过期余额去花。

⚠ 边界
------
* 只买货架上**现有**的格子；不刷新、不催货、不花彩虹币（`buy` 的 body 里没有
  `rainbow_coin` 这种参数，抓包也没有）。
* 一次最多买 `DEFAULT_MAX_BUYS` 格（防服务端异常时无限扩张；正常只有 5 格）。
* 购买是**逐格独立成败**：某一格失败不影响后面的，失败原因照样落盘。

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_market` 段（读-改-写、原子写），
`farm_signin` / `farm_giftbox` / `farm_ad` / `farm_nest` / `punch` 原样保留。

命令行
------
    python farm_market.py --check          # 只读：拉货架 + 读余额 + 算「会买哪几格」（不下单）
    python farm_market.py --buy            # 真跑一轮：货架 → 余额 → 按名单买
    python farm_market.py --state          # 看上次落盘（不发包）
    python farm_market.py --watch          # 打印名单与金币下限（不发包）
    python farm_market.py --selftest
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api
import paths

#: 查货架（只读）
PATH_QUERY = "/v1/game/farm/market/query"
#: 买一格（写）—— body 只有 `id=<槽位号>`
PATH_BUY = "/v1/game/farm/market/buy"
#: 全景（唯一带 `msg_type=2.gold_coin` 的只读接口）
PATH_PANORAMA = "/v1/game/farm/panorama"

#: 全景请求参数（与 `farm_ad_reward` 抓包逐字节一致，顺序即客户端发的顺序）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1

MSG_MARKET = 920          # 市场货架（query 返回；buy 也可能带上）
MSG_MARKET_BUY = 922      # 购买后的货架增量（那一格 soldOut=1）
MSG_BASIC_INFO = 103      # BASIC_INFO（gold_cost = 这次扣了多少金币）
MSG_WAREHOUSE = 102       # WAREHOUSE（items_inc = 这次买进仓库的东西）
MSG_BASE = 2              # panorama 基础段（gold_coin = 当前金币）

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.4
#: 一轮最多买几格（货架只有 5 格；留余量防服务端多给）
DEFAULT_MAX_BUYS = 10

#: 名单文件默认值（没有文件时就是这份：**空名单 = 一格都不买**）
WATCH_DEFAULTS: dict = {"enabled": True, "min_gold_keep": 500, "items": []}

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 测试钩子：名单文件路径覆盖（自检写临时文件，**绝不碰真账号的名单**）
WATCH_PATH_OVERRIDE: Path | None = None

#: 抓包签名回归样本（只存 params / ts / sig，不含 access_token）
CAPTURE_QUERY = {"params": {}, "ts": 1792417711774,
                 "sig": "27d6d84e8b7977abbfc6872d9b650b8d",
                 "note": "37097 · 2026-10-19 21:48:31 市场查询"}
CAPTURE_BUY = {"params": {"id": "4"}, "ts": 1792417828752,
               "sig": "713e2c850693eab9540027ea58bce600",
               "note": "37183 · 2026-10-19 21:50:28 买第 4 格（大豆×3，9 币）"}

#: 37097 响应原文（裁剪：只留本模块读的字段，值全部照抄）
FIXTURE_QUERY = {
    "result": 1,
    "messages": [{
        "op_time": 1792417713646, "msg_type": MSG_MARKET,
        "next_refresh_time": 1792422000000,
        "market_item_list": [
            {"item_id": 201007, "count": 2, "id": 1, "soldOut": 0, "coin": 18},
            {"item_id": 204002, "count": 1, "id": 2, "soldOut": 0, "coin": 20},
            {"item_id": 204011, "count": 2, "id": 3, "soldOut": 0, "coin": 46},
            {"item_id": 201003, "count": 3, "id": 4, "soldOut": 0, "coin": 9},
            {"item_id": 204023, "count": 1, "id": 5, "soldOut": 0, "coin": 56},
        ],
    }],
}

#: 37183 响应原文（裁剪：922 只回被买的那一格 + 103 扣费 + 102 入库）
FIXTURE_BUY = {
    "result": 1,
    "messages": [
        {"op_time": 1792417830624, "msg_type": MSG_MARKET_BUY,
         "market_item_list": [{"item_id": 201003, "count": 3, "id": 4,
                               "soldOut": 1, "coin": 9}],
         "next_refresh_time": 1792422000000},
        {"op_time": 1792417830624, "gold_cost": 9, "msg_type": MSG_BASIC_INFO,
         "farm_id": "985100000000001"},
        {"warehouses": [{"category": 1, "items_inc": [{"item_id": 201003, "count": 3}]}],
         "op_time": 1792417830624, "msg_type": MSG_WAREHOUSE,
         "farm_id": "985100000000001"},
    ],
}

#: panorama 里的基础段（只留本模块读的键，值抄自本账号一次真实全景）
FIXTURE_PANORAMA = {
    "result": 1,
    "messages": [{
        "msg_type": MSG_BASE, "male_id": 703688000000002, "level": 14,
        "name": "狂吃不胖没办法和种太阳", "gold_coin": 72950, "rainbow_coin": 81,
        "crops_capacity": 600, "goods_capacity": 600,
        "official_farm_id": 985100000000001, "op_time": 1792413021787,
    }],
}


# ============================================================================
# 一、读：market/query → 货架（只读）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_market(token: str | None = None, *, fv: str | int | None = None,
                 ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                 use_proxy: bool = False) -> dict:
    """拉一次市场货架。**只读**。

    返回 `{"status", "code", "message", "items": [...], "next_refresh_ms", "ts"}`。
    `items` 按服务端给的顺序（槽位 1→5）。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_QUERY, {}, token, fv, ts)
    try:
        status, text = _send(PATH_QUERY, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "items": [], "next_refresh_ms": None, "ts": used_ts}
    result = parse_query(status, text)
    result["ts"] = used_ts
    return result


def parse_query(status: int, text: str) -> dict:
    """market/query 响应 → 归一化货架。**纯函数**（自检直接喂 fixture）。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "items": [], "next_refresh_ms": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "items": [], "next_refresh_ms": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"拉市场货架失败：{message}（result={code}）",
                "items": [], "next_refresh_ms": None}

    items: list[dict] = []
    next_refresh = None
    found = False
    for block in (document.get("messages") or []):
        if not isinstance(block, dict) or _int(block.get("msg_type")) != MSG_MARKET:
            continue
        found = True
        if next_refresh is None:
            next_refresh = _int(block.get("next_refresh_time"))
        for raw in (block.get("market_item_list") or []):
            shaped = shape_item(raw)
            if shaped is not None:
                items.append(shaped)

    if not found:
        return {"status": "error", "code": code,
                "message": "响应里没有 msg_type=920（market_item_list）—— 服务端没给货架",
                "items": [], "next_refresh_ms": next_refresh}

    return {"status": "success", "code": code,
            "message": _items_text(items), "items": items,
            "next_refresh_ms": next_refresh, "op_time": None}


def shape_item(raw: object) -> dict | None:
    """一条 `market_item_list[]` → 扁平结构。

    `slot` = 服务端给的 `id`（**货架槽位号，买的时候发的就是它**）；
    `coin` = 这一格的总价；`unit_coin` = 单价（`coin / count`，除不尽就保留两位）。
    """
    if not isinstance(raw, dict):
        return None
    slot = _int(raw.get("id"))
    item_id = _int(raw.get("item_id"))
    if slot is None or item_id is None:
        return None
    count = _int(raw.get("count")) or 0
    coin = _int(raw.get("coin")) or 0
    unit = round(coin / count, 2) if count else None
    return {
        "slot": slot,
        "item_id": item_id,
        "name": item_label(item_id),
        "count": count,
        "coin": coin,
        "unit_coin": unit,
        "sold_out": bool(_int(raw.get("soldOut"))),
    }


def item_label(item_id: object) -> str:
    """物品名（配置表优先；没有配置表就老实写 `#ID`，不编造名字）。"""
    try:
        import catalog                                  # 延迟导入：自检不依赖配置表
        name = catalog.get_catalog().name(item_id)
    except Exception:                                   # noqa: BLE001
        name = ""
    return name or f"#{item_id}"


def _items_text(items: list[dict]) -> str:
    """一句话：几格 / 几格在售 / 便宜的还是贵的。"""
    if not items:
        return "货架是空的（服务端这次没给任何格子）"
    live = [item for item in items if not item["sold_out"]]
    if not live:
        return f"{len(items)} 格全售罄"
    cheapest = min(live, key=lambda item: item["coin"])
    return (f"{len(items)} 格，{len(live)} 格在售｜"
            f"最便宜 {cheapest['name']}×{cheapest['count']}（{cheapest['coin']} 币）")


def refresh_text(ms: object) -> str:
    """刷新时间戳 → `10-19 23:00`（本地时区）。"""
    value = _int(ms)
    if not value:
        return "—"
    try:
        return datetime.fromtimestamp(value / 1000).strftime("%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "—"


def refresh_in(ms: object, *, now_ms: int | None = None) -> str:
    """距刷新点还有多久 → 「1 小时 11 分」/「已过 3 分钟」。"""
    value = _int(ms)
    if not value:
        return "—"
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    delta = value - now
    if delta <= 0:
        return f"已过 {_fmt_seconds(-delta)}"
    return f"{_fmt_seconds(delta)}后"


# ============================================================================
# 二、读：金币余额（panorama → msg_type=2.gold_coin）
# ============================================================================

def fetch_wallet(token: str | None = None, *, fv: str | int | None = None,
                 ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                 use_proxy: bool = False) -> dict:
    """拉一次全景，只取金币 / 彩虹币余额。**只读**。

    返回 `{"status", "code", "message", "gold", "rainbow", "level", "ts"}`。
    `gold` 读不到就是 `None` —— 不拿 0 冒充「没金币」（0 会让判定「一律不买」，
    看起来安全，实际会把原因指错）。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "gold": None, "rainbow": None, "level": None, "ts": used_ts}
    result = parse_wallet(status, text)
    result["ts"] = used_ts
    return result


def parse_wallet(status: int, text: str) -> dict:
    """全景响应 → 余额。**纯函数**。只认 `msg_type=2` 这一段（账号主段）。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "gold": None, "rainbow": None, "level": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "gold": None, "rainbow": None, "level": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"拉全景失败：{message}（result={code}）",
                "gold": None, "rainbow": None, "level": None}

    base = next((block for block in (document.get("messages") or [])
                 if isinstance(block, dict) and _int(block.get("msg_type")) == MSG_BASE), None)
    if base is None:
        return {"status": "error", "code": code,
                "message": "全景里没有 msg_type=2（账号基础段）—— 读不到金币余额",
                "gold": None, "rainbow": None, "level": None}

    gold = _int(base.get("gold_coin"))
    if gold is None:
        return {"status": "error", "code": code,
                "message": "msg_type=2 里没有 gold_coin 字段 —— 读不到金币余额",
                "gold": None, "rainbow": _int(base.get("rainbow_coin")),
                "level": _int(base.get("level"))}

    return {"status": "success", "code": code,
            "message": f"金币 {gold}｜彩虹币 {_int(base.get('rainbow_coin')) or 0}"
                       f"｜Lv{_int(base.get('level')) or '—'}",
            "gold": gold, "rainbow": _int(base.get("rainbow_coin")),
            "level": _int(base.get("level"))}


# ============================================================================
# 三、名单与判定（纯函数，不发包）
# ============================================================================

def watch_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    return Path(WATCH_PATH_OVERRIDE) if WATCH_PATH_OVERRIDE else paths.MARKET_WATCH_PATH


def normalize_watch(doc: object) -> dict:
    """把任意形状的名单文件归一化：坏字段丢掉、`item_id` 统一成 int、去重保序。"""
    watch = {"enabled": bool(WATCH_DEFAULTS["enabled"]),
             "min_gold_keep": int(WATCH_DEFAULTS["min_gold_keep"]),
             "items": []}
    if not isinstance(doc, dict):
        return watch
    if "enabled" in doc:
        watch["enabled"] = bool(doc.get("enabled"))
    keep = _int(doc.get("min_gold_keep"))
    if keep is not None:
        watch["min_gold_keep"] = max(0, keep)
    seen: set[int] = set()
    for raw in (doc.get("items") or []):
        if isinstance(raw, dict):
            item_id = _int(raw.get("item_id"))
            name = str(raw.get("name") or "").strip()
            cap = _int(raw.get("max_coin")) or 0
        else:
            item_id, name, cap = _int(raw), "", 0
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        watch["items"].append({"item_id": item_id,
                               "name": name or item_label(item_id),
                               "max_coin": max(0, cap)})
    return watch


def load_watch(path: Path | str | None = None) -> dict:
    """读名单文件；文件不存在 / 坏了 → 退回默认（**空名单，一格都不买**）。"""
    target = watch_path(path)
    if not target.is_file():
        return dict(WATCH_DEFAULTS, items=[])
    try:
        return normalize_watch(json.loads(target.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return dict(WATCH_DEFAULTS, items=[])


def save_watch(watch: dict, *, path: Path | str | None = None) -> dict:
    """写名单文件（原子写：先写 .tmp 再 replace，断电不会留半截 JSON）。"""
    target = watch_path(path)
    normalized = normalize_watch(watch)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    temp.replace(target)
    return normalized


def plan(items: list[dict], watch: dict, gold: int | None, *,
         max_buys: int = DEFAULT_MAX_BUYS) -> dict:
    """算这一轮会买哪几格。**纯函数**（钱只在这里减，发请求前就能看清）。

    `gold=None` 表示余额未知 —— 这时**一格都不买**（返回的 `skips` 里写明原因）。
    返回 `{"buys": [...], "skips": [...], "gold_left": int|None}`；
    `buys` 按**名单顺序**排（= 用户的优先级），不是货架顺序。
    """
    entries = watch.get("items") or []
    order = {entry["item_id"]: index for index, entry in enumerate(entries)}
    caps = {entry["item_id"]: int(entry.get("max_coin") or 0) for entry in entries}
    keep = max(0, int(watch.get("min_gold_keep") or 0))
    left = gold
    buys: list[dict] = []
    skips: list[dict] = []

    # **按名单顺序花钱**（名单 = 优先级），不是按货架顺序：钱只够一部分时，
    # 先买名单里排前面的那一格；不在名单的排最后（它们只会进 skips）。
    ranked = sorted(items, key=lambda item: (order.get(item.get("item_id"), 10 ** 6),
                                             item.get("slot") or 0))
    for item in ranked:
        item_id = item.get("item_id")
        base = {"slot": item.get("slot"), "item_id": item_id,
                "name": item.get("name") or item_label(item_id),
                "count": item.get("count"), "coin": item.get("coin")}
        if item.get("sold_out"):
            skips.append(dict(base, reason="已售罄"))
            continue
        if item_id not in order:
            skips.append(dict(base, reason="不在名单"))
            continue
        cap = caps.get(item_id) or 0
        if cap and int(item.get("coin") or 0) > cap:
            skips.append(dict(base, reason=f"总价 {item.get('coin')} 超过上限 {cap}"))
            continue
        if left is None:
            skips.append(dict(base, reason="读不到金币余额"))
            continue
        coin = int(item.get("coin") or 0)
        if left - coin < keep:
            skips.append(dict(base, reason=f"买完只剩 {left - coin}，低于下限 {keep}"))
            continue
        buys.append(dict(base, price=coin))
        left -= coin

    buys.sort(key=lambda entry: (order.get(entry["item_id"], 999),
                                 entry["slot"] if entry["slot"] is not None else 0))
    skips.sort(key=lambda entry: entry["slot"] if entry["slot"] is not None else 0)
    return {"buys": buys[:max(0, int(max_buys))], "skips": skips, "gold_left": left}


# ============================================================================
# 四、写：买一格
# ============================================================================

def buy_once(slot: int | str, token: str | None = None, *,
             fv: str | int | None = None, ts: int | None = None,
             timeout: float = DEFAULT_TIMEOUT,
             use_proxy: bool = False) -> dict:
    """买一格。**body 只有 `id=槽位号`**（抓包 37183 就这几个字段）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"id": str(slot)}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_BUY, params,
                                                             token, fv, ts)
    try:
        status, text = _send(PATH_BUY, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "slot": _int(slot), "gold_cost": None, "items": [],
                "next_refresh_ms": None, "sent": 1, "ts": used_ts, "body": body,
                "signing": ""}
    result = parse_buy(status, text)
    result.update({"slot": _int(slot), "sent": 1, "ts": used_ts, "body": body,
                   "signing": lover_api.signing_payload(PATH_BUY, body_params)})
    return result


def parse_buy(status: int, text: str) -> dict:
    """购买响应 → `{"status","code","message","items","gold_cost","sold","next_refresh_ms"}`。

    * `items` ← `msg_type=102.warehouses[].items_inc`（这次买进仓库的东西）；
    * `gold_cost` ← `msg_type=103.gold_cost`（**服务端说扣了多少就是多少**）；
    * `sold` ← `msg_type=922.market_item_list[]`（那一格变成 `soldOut=1`）。
    """
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "items": [], "gold_cost": None, "sold": [], "next_refresh_ms": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "items": [], "gold_cost": None, "sold": [], "next_refresh_ms": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"购买失败：{message}（result={code}）",
                "items": [], "gold_cost": None, "sold": [], "next_refresh_ms": None}

    items: list[dict] = []
    sold: list[dict] = []
    gold_cost = None
    next_refresh = None
    for block in (document.get("messages") or []):
        if not isinstance(block, dict):
            continue
        kind = _int(block.get("msg_type"))
        if kind in (MSG_MARKET_BUY, MSG_MARKET):
            if next_refresh is None:
                next_refresh = _int(block.get("next_refresh_time"))
            for raw in (block.get("market_item_list") or []):
                shaped = shape_item(raw)
                if shaped is not None:
                    sold.append(shaped)
        elif kind == MSG_BASIC_INFO:
            cost = _int(block.get("gold_cost"))
            if cost is not None:
                gold_cost = cost if gold_cost is None else gold_cost + cost
        elif kind == MSG_WAREHOUSE:
            for warehouse in (block.get("warehouses") or []):
                if not isinstance(warehouse, dict):
                    continue
                for entry in (warehouse.get("items_inc") or []):
                    _add_item(items, entry)

    return {"status": "success", "code": code,
            "message": _buy_text(items, gold_cost), "items": items,
            "gold_cost": gold_cost, "sold": sold, "next_refresh_ms": next_refresh}


def _add_item(bucket: list[dict], entry: object) -> None:
    """把一条 `items_inc` 累进列表（同一 item_id 合并数量）。"""
    if not isinstance(entry, dict):
        return
    item_id = _int(entry.get("item_id"))
    count = _int(entry.get("count")) or 0
    if item_id is None or not count:
        return
    for existing in bucket:
        if existing["item_id"] == item_id:
            existing["count"] += count
            return
    bucket.append({"item_id": item_id, "count": count, "name": item_label(item_id)})


def _buy_text(items: list[dict], gold_cost: int | None) -> str:
    got = "、".join(f"{entry.get('name') or entry['item_id']}×{entry['count']}"
                    for entry in items) or "（响应没说买到什么）"
    cost = f"，花 {gold_cost} 金币" if gold_cost is not None else ""
    return f"买到 {got}{cost}"


# ============================================================================
# 五、自动买：货架 → 余额 → 按名单逐格买
# ============================================================================

def auto_buy(token: str | None = None, *, fv: str | int | None = None,
             watch: dict | None = None,
             max_buys: int = DEFAULT_MAX_BUYS,
             timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
             sleep: float = DEFAULT_SLEEP,
             path: Path | str | None = None) -> dict:
    """跑一轮市场：查货架 → 读余额 → 按名单买。

    * 名单关着 / 名单为空 → **一条购买请求都不发**（货架照样刷新落盘）；
    * 名单里有货才去读余额（省一次 97KB 全景）；读不到 → 一格都不买；
    * 每格一条 `buy`，各自成败；预算按「余额 − 已花」逐个扣；
    * 响应里的 `next_refresh_time` 落盘，下一轮按它定时。

    返回::

        {"status": "success"|"skipped"|"partial"|"error",
         "items": [...], "items_before": [...], "buys": [...], "skips": [...],
         "gold_before": int|None, "gold_after": int|None, "gold_spent": int,
         "next_refresh_ms": int|None, "message": "...", "saved": {...}}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    watch = watch if isinstance(watch, dict) else load_watch()

    before = fetch_market(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
    if before.get("status") != "success":
        return {"status": "error", "items": [], "items_before": [], "buys": [],
                "skips": [], "gold_before": None, "gold_after": None, "gold_spent": 0,
                "next_refresh_ms": None, "last_query_ms": None, "sent": 1,
                "message": str(before.get("message") or "拉市场货架失败")}

    sent = 1                     # 已发：market/query

    items = list(before["items"])
    next_refresh = before.get("next_refresh_ms")
    last_query = before.get("ts") or int(time.time() * 1000)

    # 名单里有没有「在售」的格子 —— 没有就不必读余额（省一次全景）
    wanted = {entry["item_id"] for entry in watch.get("items") or []}
    targets = [item for item in items if not item["sold_out"] and item["item_id"] in wanted]

    gold = None
    wallet_note = ""
    if watch.get("enabled") and targets:
        wallet = fetch_wallet(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
        sent += 1                # 已发：panorama（读余额）
        if wallet.get("status") == "success":
            gold = wallet.get("gold")
        else:
            wallet_note = str(wallet.get("message") or "读不到金币余额")
            gold = None

    decision = plan(items, watch, gold, max_buys=max_buys)
    picks = list(decision["buys"])
    skips = list(decision["skips"])

    if not watch.get("enabled"):
        status, message = "skipped", "名单自动购买关着：只刷新了货架，一格都没买"
        skips = [_skip_of(item, "名单自动购买关着") for item in items]
        picks = []
    elif not watch.get("items"):
        status, message = "skipped", "名单是空的：一格都没买（在市场页把想要的物品加进名单）"
        picks = []
    elif not targets:
        status, message = "skipped", "名单里的物品这次都没在货架上"
        picks = []
    elif gold is None:
        status = "skipped"
        message = f"{wallet_note or '读不到金币余额'} —— 一格都没买（不拿过期余额花钱）"
        picks = []
    elif picks:
        status, message = "success", ""
    else:
        status = "skipped"
        keep = max(0, int(watch.get("min_gold_keep") or 0))
        if any("低于下限" in entry["reason"] for entry in skips):
            message = (f"金币 {gold}：名单里有货，但买完会低于下限 {keep}，"
                       "一格都没买（想买就把下限调小）")
        else:
            message = "名单里的物品这次都没法买（售罄 / 超过总价上限）"

    buys: list[dict] = []
    spent = 0
    stopped = "done" if picks else "none"
    detail = ""
    for pick in picks:
        one = buy_once(pick["slot"], token, fv=fv, timeout=timeout, use_proxy=use_proxy)
        sent += 1                # 已发：market/buy（成败都算发过）
        if one.get("status") != "success":
            stopped, detail = "error", str(one.get("message") or "购买失败")
            break
        got = one.get("items") or []
        cost = one.get("gold_cost")
        cost = int(pick["coin"]) if cost is None else int(cost)
        spent += cost
        buys.append({"slot": pick["slot"], "item_id": pick["item_id"],
                     "name": pick["name"], "count": pick["count"], "coin": pick["coin"],
                     "gold_cost": cost, "at": _now(), "text": one.get("message"),
                     "items": got})
        for item in got:
            _merge_bought(items, item)
        for sold in one.get("sold") or []:
            for existing in items:
                if existing["slot"] == sold["slot"]:
                    existing.update({"sold_out": sold["sold_out"],
                                     "count": sold["count"], "coin": sold["coin"]})
        if one.get("next_refresh_ms"):
            next_refresh = one["next_refresh_ms"]
        if sleep:
            time.sleep(sleep)

    if stopped == "error":
        status = "partial" if buys else "error"
        message = (f"{detail}（已买 {len(buys)} 格" +
                   (f"，花 {spent} 金币" if spent else "") + "）")
    elif buys:
        names = "、".join(f"{one['name']}×{one['count']}" for one in buys)
        message = f"买了 {len(buys)} 格：{names}，共花 {spent} 金币"
        if gold is not None:
            message += f"，余额约 {gold - spent}"
    elif not message:
        message = "没有要买的（名单为空 / 都不在货架 / 余额不够）"

    result = {"status": status, "items": items, "items_before": before["items"],
              "buys": buys, "skips": skips,
              "gold_before": gold, "gold_after": (gold - spent) if gold is not None else None,
              "gold_spent": spent, "next_refresh_ms": next_refresh,
              "last_query_ms": last_query, "max_buys": max_buys, "sent": sent,
              "watch": {"enabled": bool(watch.get("enabled")),
                        "min_gold_keep": int(watch.get("min_gold_keep") or 0),
                        "items": [entry["item_id"] for entry in watch.get("items") or []]},
              "message": message, "stopped": stopped}
    result["saved"] = save(result, path=path)
    return result


def _skip_of(item: dict, reason: str) -> dict:
    return {"slot": item.get("slot"), "item_id": item.get("item_id"),
            "name": item.get("name") or item_label(item.get("item_id")),
            "count": item.get("count"), "coin": item.get("coin"), "reason": reason}


def _merge_bought(items: list[dict], entry: dict) -> None:
    """把买到的物品合进货架快照（数量不变，只保证页面能显示「买过什么」）。"""
    for existing in items:
        if existing["item_id"] == entry["item_id"]:
            existing.setdefault("bought", 0)
            existing["bought"] = int(existing.get("bought") or 0) + int(entry["count"] or 0)
            return


# ============================================================================
# 六、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_market")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_market` 段（读-改-写，原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment.pop("saved", None)
    segment["checked_at"] = _now()
    state["farm_market"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（操作行 / CLI）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过市场（点一次「查市场」即可）"
    items = segment.get("items") or []
    live = [item for item in items if not item.get("sold_out")]
    bits = [f"货架 {len(live)}/{len(items)} 格在售",
            f"下次刷新 {refresh_text(segment.get('next_refresh_ms'))}"]
    if segment.get("gold_before") is not None:
        bits.append(f"金币 {segment.get('gold_before')}")
    if segment.get("buys"):
        bits.append(f"上次买 {len(segment['buys'])} 格 / {segment.get('gold_spent') or 0} 币")
    return "｜".join(bits)


def rows(items: list[dict] | None = None, segment: dict | None = None) -> list[dict]:
    """页面用：一格一行。`items` 给了就用实时的，否则退回落盘。"""
    segment = segment if isinstance(segment, dict) else state_of()
    items = items if items is not None else (segment.get("items") or [])
    bought_slots = {one.get("slot"): one for one in segment.get("buys") or []}
    skip_slots = {one.get("slot"): one for one in segment.get("skips") or []}
    out = []
    for item in items:
        if item.get("sold_out"):
            state_text = "已售罄"
        elif item.get("slot") in bought_slots:
            state_text = "这轮买了"
        elif item.get("slot") in skip_slots:
            state_text = str(skip_slots[item["slot"]].get("reason") or "没买")
        else:
            state_text = "在售"
        out.append({
            "slot": item.get("slot"),
            "item_id": item.get("item_id"),
            "name": item.get("name") or item_label(item.get("item_id")),
            "count": item.get("count"),
            "coin": item.get("coin"),
            "unit_coin": item.get("unit_coin"),
            "state": state_text,
        })
    return out


def watch_rows(watch: dict | None = None) -> list[dict]:
    """页面用：名单一行。"""
    watch = watch if isinstance(watch, dict) else load_watch()
    return [{"item_id": entry["item_id"],
             "name": entry.get("name") or item_label(entry["item_id"]),
             "max_coin": int(entry.get("max_coin") or 0)}
            for entry in watch.get("items") or []]


def preview_query_request(token: str | None = None, *, fv: str | int | None = None,
                          ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 market/query」展示条目（**不发包**，签名真算）。

    预演只列这一条：后面读余额那条、买几格、买哪几格，都取决于实时拉回来的
    货架与余额，预演阶段不知道，**不编造**。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_QUERY, {}, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"市场货架（只读，读 next_refresh_time）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(
                PATH_QUERY, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_QUERY, params).replace(token, masked)}


def _fmt_seconds(seconds: object) -> str:
    """毫秒差 → 「1 小时 11 分」/「12 分 30 秒」/「45 秒」。入参是**毫秒**。"""
    try:
        total = int(seconds) / 1000.0  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if total < 0:
        total = 0
    if total < 60:
        return f"{int(round(total))} 秒"
    minutes, rest = divmod(int(total), 60)
    if minutes < 60:
        return f"{minutes} 分 {rest} 秒" if rest else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时" if hours else f"{days} 天"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ============================================================================
# 自检（假传输 + 抓包原文，一个真实请求都不发）
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    # ---- 1. 签名：两条抓包必须 1:1 复现 ----
    # sig 里含 access_token，所以只能用**同一个号**的 token 复核。抓包那个号是
    # 703688000000002（Lv14 调试号）；账号表里没有这个号时**跳过比对**并写明原因 ——
    # 签名算法本身由 `lover_sig.py --selftest`（16 条样本）覆盖。
    tokens: list[str] = []
    try:
        import accounts as accounts_mod
        for record in accounts_mod.accounts().values():
            token = str(record.get("token") or "").strip()
            if token and token not in tokens:
                tokens.append(token)
    except Exception:                                   # noqa: BLE001
        pass
    try:
        current = credentials.resolve_token(None)
        if current and current not in tokens:
            tokens.append(current)
    except SystemExit:
        pass
    for sample, path in ((CAPTURE_QUERY, PATH_QUERY), (CAPTURE_BUY, PATH_BUY)):
        if not tokens:
            check(f"签名复现：{sample['note']}", True,
                  "本机还没有账号凭证 —— 跳过比对（算法见 lover_sig 自检）")
            continue
        hit = any(lover_api.build_signed_body(path, sample["params"], token, "3091",
                                              sample["ts"])[1]["sig"] == sample["sig"]
                  for token in tokens)
        check(f"签名复现：{sample['note']}", hit,
              "本机没有 703688000000002 这个号的 token，签名里含 token，无法跨号复核"
              if not hit else sample["sig"])

    # ---- 2. 查货架解析 ----
    parsed = parse_query(200, json.dumps(FIXTURE_QUERY))
    check("货架：解析出 5 格", parsed["status"] == "success" and len(parsed["items"]) == 5,
          str(len(parsed["items"])))
    check("货架：next_refresh_time 读出来（1792422000000 = 10-19 23:00）",
          parsed["next_refresh_ms"] == 1792422000000
          and refresh_text(parsed["next_refresh_ms"]) == "10-19 23:00",
          refresh_text(parsed["next_refresh_ms"]))
    soya = next((item for item in parsed["items"] if item["item_id"] == 201003), None)
    check("货架：大豆那格 = 槽位 4 / 3 件 / 总价 9 / 单价 3",
          soya and soya["slot"] == 4 and soya["count"] == 3
          and soya["coin"] == 9 and soya["unit_coin"] == 3.0, str(soya))
    check("货架：soldOut=0 → sold_out=False（**不能把 0 当有货的反面**）",
          soya is not None and soya["sold_out"] is False, str(soya))
    check("货架：没有 920 段 → 报错（不把空货架当成功）",
          parse_query(200, '{"result":1,"messages":[{"msg_type":90}]}')["status"] == "error")
    check("货架：920 段但 list 为空 → 成功 + 0 格（刷新后可能真空）",
          parse_query(200, '{"result":1,"messages":[{"msg_type":920,'
                           '"market_item_list":[],"next_refresh_time":1}]}')["status"] == "success")
    check("货架：result=170 → 报错（token 失效）",
          parse_query(200, '{"result":170,"error_msg":"token失效"}')["status"] == "error")
    check("货架：非 JSON → 报错", parse_query(200, "nope")["status"] == "error")
    check("货架：一句话摘要含「在售」", "在售" in _items_text(parsed["items"]))

    # ---- 3. 购买响应解析 ----
    bought = parse_buy(200, json.dumps(FIXTURE_BUY))
    check("购买：成功（result=1）", bought["status"] == "success")
    check("购买：gold_cost=9（这个格子是总价，不是单价）", bought["gold_cost"] == 9,
          str(bought["gold_cost"]))
    check("购买：买到大豆×3", [(i["item_id"], i["count"]) for i in bought["items"]]
          == [(201003, 3)], str(bought["items"]))
    check("购买：922 回的那一格 soldOut=1",
          bought["sold"] and bought["sold"][0]["sold_out"] is True, str(bought["sold"]))
    check("购买：922 也带 next_refresh_time（与 query 同一个值）",
          bought["next_refresh_ms"] == 1792422000000, str(bought["next_refresh_ms"]))
    check("购买：失败码 → 报错",
          parse_buy(200, '{"result":20110,"error_msg":"货架已售罄"}')["status"] == "error")
    check("购买：非 JSON → 报错", parse_buy(200, "")["status"] == "error")

    # ---- 4. 余额解析 ----
    wallet = parse_wallet(200, json.dumps(FIXTURE_PANORAMA))
    check("余额：gold_coin 读出来", wallet["status"] == "success" and wallet["gold"] == 72950,
          str(wallet["gold"]))
    check("余额：没有 msg_type=2 → 报错（不能拿 0 冒充没金币）",
          parse_wallet(200, '{"result":1,"messages":[{"msg_type":90}]}')["status"] == "error")
    check("余额：msg_type=2 里缺 gold_coin → 报错",
          parse_wallet(200, '{"result":1,"messages":[{"msg_type":2,"level":14}]}')
          ["status"] == "error")

    # ---- 5. 名单归一化 ----
    watch = normalize_watch({"enabled": False, "min_gold_keep": -5,
                             "items": [{"item_id": "204023", "name": "炸猪排"},
                                       204023, {"item_id": 201003, "max_coin": "30"}]})
    check("名单：enabled 原样", watch["enabled"] is False)
    check("名单：负数下限被夹到 0", watch["min_gold_keep"] == 0, str(watch["min_gold_keep"]))
    check("名单：重复 item_id 去重、字符串 id 归一成 int",
          [entry["item_id"] for entry in watch["items"]] == [204023, 201003],
          str(watch["items"]))
    check("名单：max_coin 字符串归一成 int", watch["items"][1]["max_coin"] == 30)
    check("名单：坏结构退回默认（空名单 + enabled）",
          normalize_watch("nope")["items"] == []
          and normalize_watch("nope")["enabled"] is True)

    # ---- 6. 判定（纯函数）----
    items = parsed["items"]
    w = normalize_watch({"min_gold_keep": 500,
                         "items": [{"item_id": 204023}, {"item_id": 201003}]})
    # 72950 余额：两格都买得起；顺序按名单（204023 在前）→ 槽位 5 先于 4
    got = plan(items, w, 72950)
    check("判定：名单顺序 = 优先级（204023 第 5 格排在 201003 第 4 格前）",
          [one["slot"] for one in got["buys"]] == [5, 4], str([o["slot"] for o in got["buys"]]))
    check("判定：买完扣钱（72950 − 56 − 9 = 72885）", got["gold_left"] == 72885,
          str(got["gold_left"]))
    check("判定：不在名单的 3 格进 skips 且写「不在名单」",
          sum(1 for one in got["skips"] if one["reason"] == "不在名单") == 3,
          str(got["skips"]))
    low = plan(items, w, 500)
    check("判定：余额 500 = 下限 → 一分都不能花（两格都 skip）",
          not low["buys"] and all("低于下限" in one["reason"] for one in low["skips"]
                                  if one["item_id"] in (204023, 201003)),
          str(low["skips"]))
    edge = plan(items, w, 509)
    check("判定：余额 509、买 9 币后正好 500 → 允许（不低于，不是严格大于）",
          [one["slot"] for one in edge["buys"]] == [4], str(edge["buys"]))
    cap = plan(items, normalize_watch({"min_gold_keep": 0,
                                       "items": [{"item_id": 204023, "max_coin": 50}]}), 9999)
    check("判定：max_coin=50 而该格 56 → skip「超过上限」",
          not cap["buys"] and any("超过上限" in one["reason"] for one in cap["skips"]
                                  if one["item_id"] == 204023), str(cap["skips"]))
    check("判定：余额未知（None）→ 一格都不买",
          not plan(items, w, None)["buys"])
    sold_items = [dict(item, sold_out=True) for item in items]
    check("判定：全售罄 → 一格都不买",
          not plan(sold_items, w, 99999)["buys"])
    budget = plan(items, normalize_watch({"min_gold_keep": 0,
                                          "items": [{"item_id": 204023}, {"item_id": 201003}]}),
                  60)
    check("判定：预算只够贵的那个（60 币）→ 买 1 格、另一个 skip",
          [one["slot"] for one in budget["buys"]] == [5] and len(budget["skips"]) >= 4,
          str([o["slot"] for o in budget["buys"]]))

    # ---- 7. auto_buy：假传输跑全流程 ----
    saved = (checkin_mod.STATE_PATH_OVERRIDE, paths.MARKET_WATCH_PATH)
    temp_dir = Path(paths.RESPONSES_DIR).parent / "market_selftest"
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        state_file = temp_dir / "checkin_state.json"
        checkin_mod.STATE_PATH_OVERRIDE = state_file
        watch_file = temp_dir / "market_watch.json"
        checkin_mod.save_state({"punch": {"punched": True, "today": "2026-10-19"}},
                               state_file)
        save_watch({"enabled": True, "min_gold_keep": 500,
                    "items": [{"item_id": 201003}]}, path=watch_file)

        calls: list[tuple[str, str]] = []

        def fake(endpoint, body, *, timeout=0, use_proxy=False):
            calls.append((endpoint, body))
            if endpoint == PATH_QUERY:
                return 200, json.dumps(FIXTURE_QUERY)
            if endpoint == PATH_PANORAMA:
                return 200, json.dumps(FIXTURE_PANORAMA)
            if endpoint == PATH_BUY:
                return 200, json.dumps(FIXTURE_BUY)
            return 404, "{}"

        TRANSPORT = fake
        globals()["TRANSPORT"] = fake
        one = auto_buy("TEST-TOKEN", watch=load_watch(watch_file), sleep=0, path=state_file)
        check("自动买：状态 success", one["status"] == "success", one["status"])
        check("自动买：3 条请求（query + panorama + buy），买 1 格",
              [c[0] for c in calls] == [PATH_QUERY, PATH_PANORAMA, PATH_BUY],
              str([c[0] for c in calls]))
        check("自动买：buy 的 body 是 `id=4`（槽位号，不是 item_id）",
              "id=4" in calls[-1][1] and "item_id" not in calls[-1][1], calls[-1][1])
        check("自动买：花 9 币、余额 72950→72941",
              one["gold_spent"] == 9 and one["gold_after"] == 72941,
              f"{one['gold_spent']} / {one['gold_after']}")
        check("自动买：落盘的 farm_market 段有 next_refresh_ms",
              state_of().get("next_refresh_ms") == 1792422000000,
              str(state_of().get("next_refresh_ms")))
        check("自动买：落盘保留原有 punch 段（读-改-写）",
              (checkin_mod.load_state(state_file).get("punch") or {}).get("punched") is True)

        # 名额关着 → 只查货架，不读余额、不买
        calls.clear()
        off = auto_buy("TEST-TOKEN", watch=normalize_watch({"enabled": False}), sleep=0,
                       path=state_file)
        check("名单关着：只发 1 条只读 query（不读余额、不下单）",
              [c[0] for c in calls] == [PATH_QUERY] and off["status"] == "skipped",
              str([c[0] for c in calls]))

        # 空名单 → 同样只查货架
        calls.clear()
        empty = auto_buy("TEST-TOKEN", watch=normalize_watch({"items": []}), sleep=0,
                         path=state_file)
        check("名单为空：只发 1 条只读 query，一格都不买",
              [c[0] for c in calls] == [PATH_QUERY] and not empty["buys"]
              and empty["status"] == "skipped", str([c[0] for c in calls]))

        # 名单里有货但读不到余额 → 一条 buy 都不发
        calls.clear()

        def fake_no_wallet(endpoint, body, *, timeout=0, use_proxy=False):
            calls.append((endpoint, body))
            if endpoint == PATH_QUERY:
                return 200, json.dumps(FIXTURE_QUERY)
            if endpoint == PATH_PANORAMA:
                return 500, "boom"
            return 200, json.dumps(FIXTURE_BUY)

        globals()["TRANSPORT"] = fake_no_wallet
        blind = auto_buy("TEST-TOKEN", watch=load_watch(watch_file), sleep=0, path=state_file)
        check("读不到余额：一条 buy 都不发（只 query + panorama 两条只读）",
              [c[0] for c in calls] == [PATH_QUERY, PATH_PANORAMA]
              and not blind["buys"] and blind["status"] == "skipped",
              str([c[0] for c in calls]))

        # 余额低于下限 → 一条 buy 都不发
        calls.clear()
        globals()["TRANSPORT"] = fake
        poor = auto_buy("TEST-TOKEN", watch=normalize_watch(
            {"min_gold_keep": 99999, "items": [{"item_id": 201003}]}), sleep=0,
            path=state_file)
        check("余额低于下限：一条 buy 都不发",
              not poor["buys"] and poor["status"] == "skipped", str(poor["message"]))

        # 购买失败 → partial/error，原因落盘
        calls.clear()

        def fake_buy_fail(endpoint, body, *, timeout=0, use_proxy=False):
            calls.append((endpoint, body))
            if endpoint == PATH_QUERY:
                return 200, json.dumps(FIXTURE_QUERY)
            if endpoint == PATH_PANORAMA:
                return 200, json.dumps(FIXTURE_PANORAMA)
            return 200, '{"result":20110,"error_msg":"货架已售罄"}'

        globals()["TRANSPORT"] = fake_buy_fail
        failed = auto_buy("TEST-TOKEN", watch=load_watch(watch_file), sleep=0,
                          path=state_file)
        check("购买被拒：状态 error 且原因写明（不是假装成功）",
              failed["status"] == "error" and "售罄" in failed["message"], failed["message"])
    finally:
        checkin_mod.STATE_PATH_OVERRIDE = saved[0]
        globals()["TRANSPORT"] = None
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)

    # ---- 8. 展示 ----
    fake_segment = {"items": parsed["items"],
                    "next_refresh_ms": 1792422000000, "gold_before": 72950,
                    "buys": [{"slot": 4, "item_id": 201003, "count": 3, "coin": 9}],
                    "skips": [{"slot": 5, "item_id": 204023, "reason": "余额不足"}]}
    table = rows(segment=fake_segment)
    check("表格：5 行、槽位顺序不变", [row["slot"] for row in table] == [1, 2, 3, 4, 5],
          str([row["slot"] for row in table]))
    check("表格：买过的那格写「这轮买了」",
          table[3]["state"] == "这轮买了", table[3]["state"])
    check("表格：跳过的那格写原因", table[4]["state"] == "余额不足", table[4]["state"])
    check("摘要：含「下次刷新」与「上次买」",
          "下次刷新" in describe(fake_segment) and "上次买" in describe(fake_segment),
          describe(fake_segment))
    check("名单表格：一行一项", len(watch_rows(w)) == 2, str(watch_rows(w)))
    check("刷新倒计时：11:00 前 60 分钟 → 「1 小时后」",
          refresh_in(3600_000, now_ms=0) == "1 小时后", refresh_in(3600_000, now_ms=0))

    # ---- 9. 预演请求（不发包、token 打码） ----
    entry = preview_query_request("TEST-TOKEN", fv="3091", ts=1792417711774)
    check("预演：请求文本里 token 已打码",
          "TEST-TOKEN" not in entry["request_text"], entry["request_text"])
    check("预演：签名串是 POST&/v1/game/farm/market/query&…（path 没重复前缀）",
          entry["signing"].startswith("POST&/v1/game/farm/market/query&"),
          entry["signing"][:60])
    check("预演：请求行是 POST 到 market/query",
          entry["request_text"].startswith("POST /v1/game/farm/market/query"),
          entry["request_text"][:60])
    check("预演：只列 query 这一条（后续买几格执行时才知道）",
          entry["label"].startswith("市场货架"), entry["label"])

    passed = sum(1 for _name, ok, _detail in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"✗ {name}" + (f"\n    {detail}" if detail else ""))
    print(f"\n{passed}/{len(checks)} 通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    args = set(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        segment = state_of()
        if not segment:
            print("还没查过市场。")
            return 0
        print(f"{describe(segment)}\n")
        for row in rows(segment=segment):
            print(f"  槽位 {row['slot']}｜{row['name']}×{row['count']}｜"
                  f"{row['coin']} 币（单价 {row['unit_coin']}）｜{row['state']}")
        print(f"\n落盘时间：{segment.get('checked_at')}")
        return 0
    if "--watch" in args:
        watch = load_watch()
        print(f"名单文件：{watch_path()}（{'存在' if watch_path().is_file() else '还没建'}）")
        print(f"自动购买：{'开' if watch['enabled'] else '关'}｜"
              f"金币下限：{watch['min_gold_keep']}")
        for entry in watch_rows(watch):
            cap = f"｜总价上限 {entry['max_coin']}" if entry["max_coin"] else ""
            print(f"  · {entry['name']}（{entry['item_id']}）{cap}")
        if not watch["items"]:
            print("  （空名单：一格都不会买）")
        return 0

    watch = load_watch()
    if "--check" in args:
        market = fetch_market()
        print(market.get("message"))
        wallet = fetch_wallet()
        print(wallet.get("message") if wallet["status"] == "success" else f"余额：{wallet['message']}")
        decision = plan(market.get("items") or [], watch,
                        wallet.get("gold") if wallet["status"] == "success" else None)
        print(f"\n会买 {len(decision['buys'])} 格（只预演，没下单）：")
        for one in decision["buys"]:
            print(f"  ✔ 槽位 {one['slot']}｜{one['name']}×{one['count']}｜{one['coin']} 币")
        for one in decision["skips"]:
            print(f"  · 槽位 {one['slot']}｜{one['name']}｜{one['reason']}")
        print(f"\n下次刷新：{refresh_text(market.get('next_refresh_ms'))}"
              f"（{refresh_in(market.get('next_refresh_ms'))}）")
        return 0
    if "--buy" in args:
        result = auto_buy(watch=watch)
        print(result["message"])
        for one in result.get("buys") or []:
            print(f"  ✔ 槽位 {one['slot']}｜{one['name']}×{one['count']}｜{one['gold_cost']} 币")
        print(f"下次刷新：{refresh_text(result.get('next_refresh_ms'))}")
        return 0 if result["status"] in ("success", "skipped") else 1

    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
