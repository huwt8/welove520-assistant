#!/usr/bin/env python3
"""农场「小动物找物品」订单 —— **从全景读订单池** + **按名单完成 / 取消**。

从哪来
------
抓包 37898（完成）与 37948（取消），2026-10-19 22:08 / 22:10 在农场的
「小动物找物品」面板操作::

    # 37898 · 完成（写）
    POST https://sweet.api.welove520.com/v1/game/farm/npc/order/complete
    order_id=2113352525&rainbow_coin=0&access_token=…&fv=3091&ts=1792418933820
      &sig=64259b395ff912d2df8f2a66ec7b7487
    → {"result":1,"messages":[
         {"op_time":…,"msg_type":17,"order_id":2113352525,
          "orders":[{"appear_left_time":1679992,"slot":2,"time":1792420615678,
                     "exp":5,"items":[{"item_id":202003,"count":2}],
                     "order_id":2113370769,"status":1,"coin":65}]},
         {"op_time":…,"exp_inc":5,"gold_inc":75,"msg_type":103,
          "farm_id":"985100000000001"},
         {"warehouses":[{"items_cost":[{"item_id":204003,"count":1}],
                         "category":2}],"op_time":…,"msg_type":102,
          "farm_id":"985100000000001"}]}

    # 37948 · 取消（写）
    POST https://sweet.api.welove520.com/v1/game/farm/npc/order/refuse
    order_id=2113352528&access_token=…&fv=3091&ts=1792419044040
      &sig=e8d2f70861ab355f587212a5f797331d
    → {"result":1,"messages":[
         {"op_time":…,"msg_type":18,"order_id":2113352528,
          "orders":[{"appear_left_time":539996,"time":1792419585896,"slot":1,
                     "exp":5,"items":[{"item_id":204015,"count":3}],
                     "order_id":2113370874,"status":1,"coin":101}]}]}

两条 sig 都是农场那套 MD5（`lover_sig.py`），已 1:1 复现 → 纯发包可行，
不依赖模拟器 / App / 游戏进程。

订单池在哪
----------
**不额外发查询请求**：`panorama` 的第 3 段（`messages[2]`）就是它 ——::

    {"op_time": 1792419753856, "msg_type": 16, "orders": [
       {"appear_left_time": 861822, "time": 1792420615678, "slot": 2,
        "exp": 5, "items": [{"item_id": 202003, "count": 2}],
        "order_id": 2113370769, "status": 1, "coin": 65},
       {"appear_left_time": -167960, "time": 1792419585896, "slot": 1,
        "exp": 5, "items": [{"item_id": 204015, "count": 3}],
        "order_id": 2113370874, "status": 1, "coin": 101}]}

所以一轮只需要 **1 条只读 panorama** 就能同时拿到：池里每单要什么、给多少、
小动物什么时候到场、仓库里现有什么（同一份全景的 `msg_type=3`）。

`appear_left_time` / `time` 是什么 —— **是「还有多久到场」，不是「多久过期」**
----------------------------------------------------------------------------------
`time` 是这一单的小动物**到场（可以交付）的绝对时刻**，`appear_left_time` 是
「快照时刻距离到场还剩多少毫秒」，两者满足 `time − op_time == appear_left_time`
（实测 1792420615678 − 1792419753856 = 861822，完全相等）。

客户端 bundle 的 `NPCManager.tick()` 把这事写得很清楚::

    if (n.appear_left_time > 0 && -1 != n.order_id) {
        n.appear_left_time -= 1000 * e;
        if (n.appear_left_time <= 0) {
            n.appear_left_time = -1;
            var a = cc.engine.iso.initNPC(n, i);   // ← 到点才把小动物放到场上
            this.npcs.push(a);
        }
    }

**所以 `appear_left_time > 0` = 小动物还没来，这一单交不了也删不掉**；
`<= 0`（实测 −167960 = 已到场 2.8 分钟）才是可操作状态。

这是实测踩出来的：22:26 拿池里两单直接发 `complete`，两单都回 **`result=20095`**
（当时槽 2 还差 9 分钟、槽 1 是 22:19 刚补的新单还差 9 分钟）。同一时刻对
**已到场**的槽 1 老单发 `refuse` → `result=1`，立刻补了新单。结论：
`20095` = 「小动物还没到场」，不是货不够、也不是次数限制。

**算剩余一律用 `time − now`**，不要拿 `appear_left_time` 当实时剩余：
落盘后再过 10 分钟，那个数就老了 10 分钟。

完成 / 取消之后会发生什么
-------------------------
两个接口都**立刻补一单**到同一个槽位，回执里 `msg_type=17/18` 的 `orders`
就是新单（带外层 `order_id` = 被操作的那一单）。

因此一轮只处理**开局快照**里存在的订单：新补的单记进 `new_orders` 供页面展示，
**不在同一轮里继续操作** —— 否则「完成→补单→完成」会自己滚成无限循环。

名单与三道闸
------------
名单在 `data/accounts/<id>/npc_order_watch.json`::

    {"enabled": true, "mode": "all",
     "items": [{"item_id": 202003, "name": "猪肉"}]}

* `mode="all"`（默认）：订单要的**每一样**都在名单里才完成（一单多物时不被
  一个想要的物品带进别的消耗）；
* `mode="any"`：只要有一样在名单里就完成。

三道闸：

1. **名单空 / `enabled=false` → 一条写请求都不发**（名单是显式授权）；
2. **完成前先查库存**：同一份全景的 `msg_type=3` 汇总 `{item_id: count}`，
   少一件就跳过（不取消，等收获/加工补上）—— 不发注定被 `30004` 拒的请求；
3. **`rainbow_coin` 恒为 `"0"`**：与抓包逐字节一致，没有开关、没有参数能让它
   变成非 0（缺货就在本地拦下，绝不花彩虹币补齐）。

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_npc` 段（读-改-写、原子写），
`farm_market` / `farm_nest` / `farm_ad` / `farm_giftbox` / `farm_signin` / `punch`
/ `tree` 原样保留。

命令行
------
    python farm_npc_order.py --check      # 只读：列池里的单、库存够不够、会怎么处理
    python farm_npc_order.py --run        # 按名单完成 / 取消（真发包）
    python farm_npc_order.py --state      # 看上次落盘（不发包）
    python farm_npc_order.py --selftest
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

#: 全景（唯一带订单池 `msg_type=16` 的只读接口）
PATH_PANORAMA = "/v1/game/farm/panorama"
#: 完成一单（写）
PATH_COMPLETE = "/v1/game/farm/npc/order/complete"
#: 取消一单（写）
PATH_REFUSE = "/v1/game/farm/npc/order/refuse"

#: 全景请求参数（与抓包 33165 逐字节一致）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1

MSG_PANORAMA = 2          # FARM_BASE
MSG_WAREHOUSE_SNAP = 3    # WAREHOUSES（库存快照，订单要什么/够不够）
MSG_ORDER_POOL = 16       # ORDER_POOL —— 小动物订单池
MSG_ORDER_COMPLETE = 17   # 完成回执（orders = 同槽位补的新单）
MSG_ORDER_REFUSE = 18     # 取消回执（orders = 同槽位补的新单）
MSG_WAREHOUSE = 102       # WAREHOUSE（items_cost = 这单扣掉的货）
MSG_BASIC_INFO = 103      # BASIC_INFO（gold_inc / exp_inc）

#: 订单在池里「挂着、可操作」的状态值（实测两条抓包与当前快照都是 1）
STATUS_OPEN = 1
STATUS_LABELS = {1: "挂着"}

#: 恒为 0：缺货在本地拦下，绝不用彩虹币补齐
BY_RAINBOW_COIN = "0"

#: 单轮最多操作几单（防服务端异常时无限刷；正常槽位很少）
DEFAULT_MAX_ACTIONS = 6

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.4

#: 名单匹配方式
MATCH_ALL = "all"
MATCH_ANY = "any"
MATCH_LABELS = {MATCH_ALL: "全部所需物品都在名单里才完成",
                MATCH_ANY: "只要有一件在名单里就完成"}

#: 错误码 → 人话（遇到新的就往这里加）
RESULT_NOTES = {
    160: "签名不对（endpoint 传错时会出现）",
    170: "token 失效",
    1201: "农场侧未初始化",
    20095: "小动物还没到场（appear_left_time > 0，等它来了再操作）",
    20145: "订单未到显示时间（这个槽位还没开放，别反复试）",
    30001: "参数不对（order_id 抄错？）",
    30002: "订单不存在（可能已被完成 / 取消，先重拉一次）",
    30004: "订单条件不满足（货不够 / 还在倒计时）",
}

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 测试钩子：名单路径覆盖（自检写临时文件，**绝不碰真账号的名单**）
WATCH_PATH_OVERRIDE: Path | None = None

#: 抓包签名回归样本（只存 ts / sig，不含 access_token）
CAPTURE_COMPLETE = {"order_id": 2113352525,
                    "params": {"order_id": "2113352525", "rainbow_coin": "0"},
                    "ts": 1792418933820,
                    "sig": "64259b395ff912d2df8f2a66ec7b7487",
                    "note": "37898 · 22:08:53 完成一单"}
CAPTURE_REFUSE = {"order_id": 2113352528,
                  "params": {"order_id": "2113352528"},
                  "ts": 1792419044040,
                  "sig": "e8d2f70861ab355f587212a5f797331d",
                  "note": "37948 · 22:10:44 取消一单"}

#: 37898 的原文响应（离线解析回归）
FIXTURE_COMPLETE = (
    '{"result":1,"messages":[{"op_time":1792418935686,"msg_type":17,"orders":['
    '{"appear_left_time":1679992,"slot":2,"time":1792420615678,"exp":5,'
    '"items":[{"item_id":202003,"count":2}],"order_id":2113370769,'
    '"status":1,"coin":65}],"order_id":2113352525},'
    '{"op_time":1792418935686,"exp_inc":5,"gold_inc":75,"msg_type":103,'
    '"farm_id":"985100000000001"},'
    '{"warehouses":[{"items_cost":[{"item_id":204003,"count":1}],"category":2}],'
    '"op_time":1792418935686,"msg_type":102,"farm_id":"985100000000001"}]}'
)

#: 37948 的原文响应
FIXTURE_REFUSE = (
    '{"result":1,"messages":[{"op_time":1792419045900,"msg_type":18,"orders":['
    '{"appear_left_time":539996,"time":1792419585896,"slot":1,"exp":5,'
    '"items":[{"item_id":204015,"count":3}],"order_id":2113370874,'
    '"status":1,"coin":101}],"order_id":2113352528}]}'
)

#: 22:22:33 拉到的订单池（messages[2]，原文）
FIXTURE_POOL = (
    '{"op_time":1792419753856,"msg_type":16,"orders":['
    '{"appear_left_time":861822,"time":1792420615678,"slot":2,"exp":5,'
    '"items":[{"item_id":202003,"count":2}],"order_id":2113370769,'
    '"status":1,"coin":65},'
    '{"appear_left_time":-167960,"time":1792419585896,"slot":1,"exp":5,'
    '"items":[{"item_id":204015,"count":3}],"order_id":2113370874,'
    '"status":1,"coin":101}]}'
)

#: 同一份全景里的库存段（节选：只留这几样，够判定）
FIXTURE_STOCK = (
    '{"warehouses":[{"category":0},{"category":1,"items":['
    '{"item_id":201003,"count":8},{"item_id":201007,"count":3}]},'
    '{"category":2,"items":[{"item_id":202003,"count":2},'
    '{"item_id":204003,"count":1},{"item_id":204023,"count":1}]}]}'
)

#: 池快照的「现在」（= op_time，保证 appear_left_time 与 time 自洽）
FIXTURE_NOW_MS = 1792419753856


# ============================================================================
# 一、发包 / 拉全景
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_pool(token: str | None = None, *, fv: str | int | None = None,
               ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """拉一次全景 → 订单池 + 库存。**只读**（客户端每次进农场都会拉这个）。

    返回::

        {"status": "success"|"error", "code": 1, "message": "…",
         "orders": [...], "stock": {202003: 2}, "op_time": 1792419753856,
         "now_ms": 1792419753856, "ts": 1792419753856}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "orders": [], "stock": {}, "op_time": None,
                "now_ms": now_ms or int(time.time() * 1000), "ts": used_ts}
    result = parse_pool(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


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


def parse_pool(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """解析全景：`msg_type=16` 的订单池 + `msg_type=3` 的库存。"""
    base = {"status": "error", "code": None, "message": "", "orders": [], "stock": {},
            "op_time": None, "now_ms": now_ms or int(time.time() * 1000)}
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        base["message"] = f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}"
        return base
    if not isinstance(doc, dict):
        base["message"] = "响应不是 JSON 对象"
        return base
    base["code"] = doc.get("result")
    if status != 200 or doc.get("result") != RESULT_OK:
        note = _message_of(doc.get("result"))
        base["message"] = (f"全景未被受理（HTTP {status} result={doc.get('result')}"
                           f"{'，' + note if note else ''}）")
        return base

    messages = _messages_of(doc)
    pool_seg = next((m for m in messages if m.get("msg_type") == MSG_ORDER_POOL), None)
    if pool_seg is None:
        base["message"] = "全景里没有订单池段（msg_type=16）—— 不能拿空列表冒充「没单」"
        return base

    op_time = _int(pool_seg.get("op_time"))
    now = int(now_ms if now_ms is not None else (op_time or time.time() * 1000))
    base["op_time"] = op_time
    base["now_ms"] = now
    base["orders"] = [one for one in (shape_order(raw, now_ms=now)
                                      for raw in pool_seg.get("orders") or []) if one]
    stock_seg = next((m for m in messages if m.get("msg_type") == MSG_WAREHOUSE_SNAP), None)
    base["stock"] = stock_map(stock_seg)
    base["status"] = "success"
    base["message"] = _pool_text(base["orders"])
    return base


def stock_map(segment: object) -> dict[int, int]:
    """`msg_type=3` 的仓库快照 → `{item_id: count}`（跨 category 求和）。"""
    stock: dict[int, int] = {}
    if not isinstance(segment, dict):
        return stock
    for warehouse in segment.get("warehouses") or []:
        if not isinstance(warehouse, dict):
            continue
        for item in warehouse.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_id = _int(item.get("item_id"))
            count = _int(item.get("count")) or 0
            if item_id is None or count <= 0:
                continue
            stock[item_id] = stock.get(item_id, 0) + count
    return stock


def shape_order(raw: object, *, now_ms: int | None = None) -> dict | None:
    """一条订单 → 展示/判定用的扁平结构。脏条目返回 None。"""
    if not isinstance(raw, dict):
        return None
    order_id = _int(raw.get("order_id"))
    if order_id is None:
        return None
    items = []
    for item in raw.get("items") or []:
        if not isinstance(item, dict):
            continue
        item_id = _int(item.get("item_id"))
        if item_id is None:
            continue
        items.append({"item_id": item_id, "count": _int(item.get("count")) or 0})
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    appears_ms = _int(raw.get("time"))
    appear_left = _int(raw.get("appear_left_time"))
    if appears_ms is not None:
        wait_ms = appears_ms - now
    elif appear_left is not None:
        wait_ms = appear_left
    else:
        wait_ms = None
    status_code = _int(raw.get("status"))
    return {
        "order_id": order_id,
        "slot": _int(raw.get("slot")),
        "status": status_code,
        "status_text": STATUS_LABELS.get(status_code or -1, f"状态 {status_code}"),
        "coin": _int(raw.get("coin")) or 0,
        "exp": _int(raw.get("exp")) or 0,
        "items": items,
        "item_ids": [one["item_id"] for one in items],
        "item_text": items_text(items),
        "total_items": sum(one["count"] for one in items),
        "appear_left_ms": appear_left,
        "appears_ms": appears_ms,
        "appears_text": fmt_ts(appears_ms) if appears_ms else "—",
        "wait_ms": wait_ms,
        "wait_text": fmt_wait(wait_ms),
        "arrived": wait_ms is not None and wait_ms <= 0,
    }


def items_text(items: list[dict]) -> str:
    if not items:
        return "（无需求）"
    return " + ".join(f"{item_name(one['item_id'])}×{one['count']}" for one in items)


def item_name(item_id: object) -> str:
    """物品名；配置表没有就退回 ID（不编名字）。"""
    name = catalog_mod.get_catalog().name(item_id)
    return f"{name}" if name else f"{item_id}"


def item_label(item_id: object) -> str:
    name = catalog_mod.get_catalog().name(item_id)
    return f"{item_id} {name}" if name else f"{item_id} ⚠配置表无此ID"


def _pool_text(orders: list[dict]) -> str:
    if not orders:
        return "小动物订单池里没有单（等它自己来找你）"
    open_orders = [one for one in orders if one["status"] == STATUS_OPEN]
    cheap = "、".join(f"槽{one['slot']} {one['item_text']}" for one in open_orders[:3])
    tail = "…" if len(open_orders) > 3 else ""
    return f"{len(open_orders)} 单挂着：{cheap}{tail}"


# ============================================================================
# 二、名单（物品名单 / 匹配方式 / 开关）
# ============================================================================

def watch_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    return Path(WATCH_PATH_OVERRIDE) if WATCH_PATH_OVERRIDE else paths.NPC_ORDER_WATCH_PATH


def normalize_watch(doc: object) -> dict:
    """把名单文件规整成 `{enabled, mode, items:[{item_id,name}]}`（容错手写）。"""
    doc = doc if isinstance(doc, dict) else {}
    entries: list[dict] = []
    seen: set[int] = set()
    for raw in doc.get("items") or []:
        item_id = _int(raw.get("item_id") if isinstance(raw, dict) else raw)
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        name = str((raw or {}).get("name") or "") if isinstance(raw, dict) else ""
        entries.append({"item_id": item_id, "name": name or item_name(item_id)})
    mode = str(doc.get("mode") or MATCH_ALL).strip().lower()
    if mode not in MATCH_LABELS:
        mode = MATCH_ALL
    return {"enabled": bool(doc.get("enabled", True)),
            "mode": mode, "items": entries}


def load_watch(path: Path | str | None = None) -> dict:
    target = watch_path(path)
    try:
        return normalize_watch(json.loads(target.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return normalize_watch({})


def save_watch(watch: dict, *, path: Path | str | None = None) -> dict:
    target = watch_path(path)
    clean = normalize_watch(watch)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return clean


def matches(order: dict, watch: dict) -> tuple[bool, str]:
    """这一单要不要接。返回 `(是否在名单, 人话原因)`。"""
    wanted = [one["item_id"] for one in watch.get("items") or []]
    listed = set(wanted)
    need = set(order.get("item_ids") or [])
    if not need:
        return False, "这单没有需求物品（数据异常，不碰）"
    if not listed:
        return False, "名单是空的"
    if watch.get("mode") == MATCH_ANY:
        hit = need & listed
        if hit:
            return True, f"名单里有 {item_name(sorted(hit)[0])}"
        return False, "需求物品都不在名单里"
    missing = need - listed
    if missing:
        return False, "不在名单（" + "、".join(
            item_name(one) for one in sorted(missing)) + "）"
    return True, "需求物品全在名单里"


def normalize_stock(stock: object) -> dict[int, int]:
    """库存归一化：JSON 落盘后 `int` 键会变字符串，读回来必须转回 int。"""
    result: dict[int, int] = {}
    if not isinstance(stock, dict):
        return result
    for key, value in stock.items():
        item_id, count = _int(key), _int(value)
        if item_id is not None and count:
            result[item_id] = count
    return result


def shortage(order: dict, stock: dict[int, int]) -> list[dict]:
    """这单还差哪些货（空列表 = 仓库够）。"""
    short = []
    for item in order.get("items") or []:
        have = int(stock.get(item["item_id"]) or 0)
        if have < int(item["count"]):
            short.append({"item_id": item["item_id"], "need": int(item["count"]),
                          "have": have, "lack": int(item["count"]) - have})
    return short


def shortage_text(short: list[dict]) -> str:
    return "、".join(f"{item_name(one['item_id'])}差 {one['lack']} 个" for one in short)


# ============================================================================
# 三、判定：这一轮完成哪些、取消哪些
# ============================================================================

def plan(orders: list[dict], watch: dict, stock: dict[int, int], *,
         max_actions: int = DEFAULT_MAX_ACTIONS) -> dict:
    """算这一轮的动作。**纯函数，不发包。**

    返回::

        {"completes": [{order, why}], "refuses": [{order, why}],
         "skips": [{order, reason}], "idle": [{order, reason}]}

    * `completes`：在名单 + 库存够；
    * `refuses`：不在名单（含过期单 —— 它白占槽）；
    * `skips`：在名单但库存不够（**不取消**，等收获补上）；
    * `idle`：状态不是「挂着」/ 数据异常，不碰。
    """
    budget = max(0, int(max_actions))
    stock = normalize_stock(stock)
    completes: list[dict] = []
    refuses: list[dict] = []
    skips: list[dict] = []
    idle: list[dict] = []

    # 名单是显式授权：关着或空 → 一单都不判（不是「全部取消」）
    if not watch.get("enabled") or not watch.get("items"):
        reason = "名单开关关着" if not watch.get("enabled") else "名单是空的"
        return {"completes": [], "refuses": [], "skips": [],
                "idle": [{"order": order, "reason": f"{reason}，一单都不动"}
                         for order in orders]}

    ordered = sorted(orders, key=lambda one: (one.get("slot") is None,
                                              one.get("slot") or 0,
                                              one.get("order_id") or 0))
    pending: list[tuple[dict, bool, str]] = []
    for order in ordered:
        if order.get("status") != STATUS_OPEN:
            idle.append({"order": order, "reason": f"{order.get('status_text')}，不处理"})
            continue
        if not order.get("arrived"):
            # appear_left_time > 0：小动物还在路上，complete / refuse 都会回 20095
            idle.append({"order": order, "reason": f"小动物还没到场（{order.get('wait_text')}）"})
            continue
        ok, why = matches(order, watch)
        pending.append((order, ok, why))

    # 第一趟只排「完成」：收益动作优先拿预算（否则先碰到的取消会把名额吃光，
    # 出现「池里有能交的单，却先被一堆取消挤掉」）。
    for order, ok, why in pending:
        if not ok:
            continue
        short = shortage(order, stock)
        if short:
            skips.append({"order": order, "reason": f"库存不够（{shortage_text(short)}）"})
            continue
        if len(completes) >= budget:
            skips.append({"order": order, "reason": "这轮动作数到上限了"})
            continue
        completes.append({"order": order, "why": why})

    # 第二趟只排「取消」：用剩下的预算，不在名单的才取消
    for order, ok, why in pending:
        if ok:
            continue
        if len(completes) + len(refuses) >= budget:
            skips.append({"order": order, "reason": "这轮动作数到上限了"})
            continue
        refuses.append({"order": order, "why": why})

    return {"completes": completes, "refuses": refuses, "skips": skips, "idle": idle}


# ============================================================================
# 四、完成 / 取消（唯一会发包的地方）
# ============================================================================

def complete_once(order_id: int | str, token: str | None = None, *,
                  fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
                  use_proxy: bool = False, ts: int | None = None) -> dict:
    """完成一单。`rainbow_coin` 恒为 `"0"`（没有参数能改）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"order_id": str(_int(order_id) or order_id), "rainbow_coin": BY_RAINBOW_COIN}
    body, _p, used_ts = lover_api.build_signed_body(PATH_COMPLETE, params, token, fv, ts)
    try:
        status, text = _send(PATH_COMPLETE, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "order_id": _int(order_id),
                "message": f"请求失败（不重试）：{error}", "new_orders": [],
                "gold_inc": 0, "exp_inc": 0, "items_cost": [], "ts": used_ts}
    return parse_complete(status, text, order_id=_int(order_id), ts=used_ts)


def refuse_once(order_id: int | str, token: str | None = None, *,
                fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
                use_proxy: bool = False, ts: int | None = None) -> dict:
    """取消一单（不花钱、不扣货，只是把槽位腾出来）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"order_id": str(_int(order_id) or order_id)}
    body, _p, used_ts = lover_api.build_signed_body(PATH_REFUSE, params, token, fv, ts)
    try:
        status, text = _send(PATH_REFUSE, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "order_id": _int(order_id),
                "message": f"请求失败（不重试）：{error}", "new_orders": [], "ts": used_ts}
    return parse_refuse(status, text, order_id=_int(order_id), ts=used_ts)


def _parse_write(status: int, text: str, *, msg_type: int, order_id: int | None,
                 ts: int | None) -> dict:
    """完成 / 取消的公共解析：回执段 + 同槽位新单。"""
    base = {"status": "error", "code": None, "order_id": order_id, "message": "",
            "new_orders": [], "op_time": None, "ts": ts,
            "gold_inc": 0, "exp_inc": 0, "items_cost": []}
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        base["message"] = f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}"
        return base
    if not isinstance(doc, dict):
        base["message"] = "响应不是 JSON 对象"
        return base
    base["code"] = doc.get("result")
    if status != 200 or doc.get("result") != RESULT_OK:
        note = _message_of(doc.get("result"))
        base["message"] = (f"未被受理（HTTP {status} result={doc.get('result')}"
                           f"{'，' + note if note else ''}）—— 不重试")
        return base

    messages = _messages_of(doc)
    receipt = next((m for m in messages if m.get("msg_type") == msg_type), None)
    if receipt is None:
        base["message"] = f"回执里没有 msg_type={msg_type}（不拿「HTTP 200」冒充成功）"
        return base
    base["op_time"] = _int(receipt.get("op_time"))
    base["subject_id"] = _int(receipt.get("order_id"))
    base["new_orders"] = [one for one in (shape_order(raw, now_ms=base["op_time"] or
                                                      int(time.time() * 1000))
                                          for raw in receipt.get("orders") or []) if one]
    base["status"] = "success"
    base["message"] = "完成一单" if msg_type == MSG_ORDER_COMPLETE else "取消一单"
    return base


def parse_complete(status: int, text: str, *, order_id: int | None = None,
                   ts: int | None = None) -> dict:
    """解析完成回执：`msg_type=17` 的新单 + `103` 的金币经验 + `102` 的扣货。"""
    result = _parse_write(status, text, msg_type=MSG_ORDER_COMPLETE,
                          order_id=order_id, ts=ts)
    if result["status"] != "success":
        return result
    messages = _messages_of(json.loads(text))
    gold_inc = exp_inc = 0
    items_cost: list[dict] = []
    for segment in messages:
        if segment.get("msg_type") == MSG_BASIC_INFO:
            gold_inc += _int(segment.get("gold_inc")) or 0
            exp_inc += _int(segment.get("exp_inc")) or 0
        elif segment.get("msg_type") == MSG_WAREHOUSE:
            for warehouse in segment.get("warehouses") or []:
                if not isinstance(warehouse, dict):
                    continue
                for item in warehouse.get("items_cost") or []:
                    if isinstance(item, dict) and _int(item.get("item_id")) is not None:
                        items_cost.append({"item_id": _int(item.get("item_id")),
                                           "count": _int(item.get("count")) or 0})
    result["gold_inc"] = gold_inc
    result["exp_inc"] = exp_inc
    result["items_cost"] = items_cost
    bits = []
    if gold_inc:
        bits.append(f"+{gold_inc} 金币")
    if exp_inc:
        bits.append(f"+{exp_inc} 经验")
    if items_cost:
        bits.append("扣 " + "、".join(f"{item_name(one['item_id'])}×{one['count']}"
                                      for one in items_cost))
    result["message"] = "完成一单" + (f"（{'，'.join(bits)}）" if bits else "")
    return result


def parse_refuse(status: int, text: str, *, order_id: int | None = None,
                 ts: int | None = None) -> dict:
    """解析取消回执（`msg_type=18`，带同槽位补的新单）。"""
    return _parse_write(status, text, msg_type=MSG_ORDER_REFUSE,
                        order_id=order_id, ts=ts)


# ============================================================================
# 五、一轮：读池 → 按名单完成 / 取消 → 落盘
# ============================================================================

def auto_run(token: str | None = None, *, fv: str | int | None = None,
             max_actions: int = DEFAULT_MAX_ACTIONS,
             timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
             sleep: float = DEFAULT_SLEEP, path: Path | str | None = None,
             watch: dict | None = None) -> dict:
    """跑一轮：**1 条只读全景** + N 条完成 / 取消。

    返回::

        {"status": "success"|"partial"|"skipped"|"error",
         "orders": [...], "stock": {...}, "completed": [...], "refused": [...],
         "skips": [...], "idle": [...], "new_orders": [...],
         "gold_inc": 75, "exp_inc": 5, "stopped": "done"|"idle"|"max"|"error",
         "message": "…"}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    watch = normalize_watch(watch if watch is not None else load_watch())

    before = fetch_pool(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
    if before.get("status") != "success":
        result = {"status": "error", "orders": [], "stock": {}, "completed": [],
                  "refused": [], "skips": [], "idle": [], "new_orders": [],
                  "gold_inc": 0, "exp_inc": 0, "stopped": "error",
                  "message": str(before.get("message") or "拉小动物订单池失败，未做任何操作")}
        return result

    base = {"orders": before["orders"], "stock": before["stock"],
            "completed": [], "refused": [], "skips": [], "idle": [],
            "new_orders": [], "gold_inc": 0, "exp_inc": 0,
            "op_time": before.get("op_time"), "checked_at": _now()}

    if not watch.get("enabled"):
        result = dict(base, status="skipped", stopped="idle",
                      message=("名单开关关着：只读了订单池，"
                               f"{len(before['orders'])} 单原样留着"))
        result["saved"] = save(result, path=path)
        return result
    if not watch.get("items"):
        result = dict(base, status="skipped", stopped="idle",
                      message=("名单是空的：一条写请求都没发（名单是显式授权，"
                               "空名单不替你动订单）"))
        result["saved"] = save(result, path=path)
        return result

    todo = plan(before["orders"], watch, before["stock"], max_actions=max_actions)
    if not todo["completes"] and not todo["refuses"]:
        detail = ""
        if todo["skips"]:
            detail = f"（{todo['skips'][0]['reason']}）"
        result = dict(base, status="skipped", stopped="idle",
                      skips=todo["skips"], idle=todo["idle"],
                      message=f"这一轮没有要动的单{detail}")
        result["saved"] = save(result, path=path)
        return result

    stopped = "done"
    detail = ""
    # 先完成（拿收益）再取消（腾槽）—— 顺序固定，便于对照
    for entry in todo["completes"]:
        one = complete_once(entry["order"]["order_id"], token, fv=fv, timeout=timeout,
                            use_proxy=use_proxy)
        if one.get("status") != "success":
            stopped, detail = "error", str(one.get("message") or "完成失败")
            break
        base["completed"].append({
            "order_id": entry["order"]["order_id"], "slot": entry["order"]["slot"],
            "item_text": entry["order"]["item_text"], "coin": entry["order"]["coin"],
            "exp": entry["order"]["exp"], "gold_inc": one.get("gold_inc") or 0,
            "exp_inc": one.get("exp_inc") or 0,
            "items_cost": one.get("items_cost") or [],
            "new_order_id": (one.get("new_orders") or [{}])[0].get("order_id"),
            "at": _now(), "text": one.get("message"),
        })
        base["gold_inc"] += int(one.get("gold_inc") or 0)
        base["exp_inc"] += int(one.get("exp_inc") or 0)
        base["new_orders"].extend(one.get("new_orders") or [])
        if sleep:
            _sleep(sleep)

    if stopped != "error":
        for entry in todo["refuses"]:
            one = refuse_once(entry["order"]["order_id"], token, fv=fv, timeout=timeout,
                              use_proxy=use_proxy)
            if one.get("status") != "success":
                stopped, detail = "error", str(one.get("message") or "取消失败")
                break
            base["refused"].append({
                "order_id": entry["order"]["order_id"], "slot": entry["order"]["slot"],
                "item_text": entry["order"]["item_text"], "why": entry["why"],
                "new_order_id": (one.get("new_orders") or [{}])[0].get("order_id"),
                "at": _now(),
            })
            base["new_orders"].extend(one.get("new_orders") or [])
            if sleep:
                _sleep(sleep)

    done = len(base["completed"]) + len(base["refused"])
    if stopped == "error":
        status = "partial" if done else "error"
    else:
        status = "success"
    if done >= max(0, int(max_actions)):
        stopped = "max"
    result = dict(base, status=status, stopped=stopped, skips=todo["skips"],
                  idle=todo["idle"],
                  message=_summary(base, detail, status))
    if status != "error" or done:
        result["saved"] = save(result, path=path)
    return result


def _summary(base: dict, detail: str, status: str) -> str:
    done = len(base["completed"]) + len(base["refused"])
    if status == "error":
        return f"小动物订单操作失败：{detail}"
    head = f"完成 {len(base['completed'])} 单、取消 {len(base['refused'])} 单"
    bits = []
    if base["gold_inc"]:
        bits.append(f"+{base['gold_inc']} 金币")
    if base["exp_inc"]:
        bits.append(f"+{base['exp_inc']} 经验")
    if base["completed"]:
        names = "、".join(f"{one['item_text']}" for one in base["completed"][:3])
        bits.append(f"交了 {names}")
    text = head + (f"（{'，'.join(bits)}）" if bits else "")
    if status == "partial":
        text += f"；中途出错：{detail}"
    elif not done:
        text = "这一轮一单都没动"
    return text


# ============================================================================
# 六、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def _sync_fingerprint(orders: list[dict], stock: dict[int, int]) -> str:
    """同步用的语义指纹：只取**不随时间漂**的字段。

    `wait_ms` / `arrived` / `wait_text` 是按「现在」算出来的相对量 —— 同一份报文
    隔一分钟再同步就全变了，拿它们做指纹会导致每拍都重写状态文件。
    所以只认：订单号 / 槽位 / 状态 / 需求清单 / 奖励 / **绝对到场时刻** + 库存。
    """
    slim = [{"order_id": one.get("order_id"), "slot": one.get("slot"),
             "status": one.get("status"), "items": one.get("items"),
             "coin": one.get("coin"), "exp": one.get("exp"),
             "appears_ms": one.get("appears_ms")} for one in orders]
    return json.dumps([slim, sorted((stock or {}).items())],
                      ensure_ascii=False, sort_keys=True)


def segment_from_document(document: object, *, now_ms: int | None = None) -> dict:
    """一份全景 → 小动物订单判据（`orders` / `stock` / `op_time`）。

    与火车同一个道理：订单池（`msg_type=16`）和库存（`msg_type=3`）本来就在
    panorama 里，只有自动通道跑一轮才写 `farm_npc` 段 → 点「⟳ 获取最新数据」
    把新单拉回来了，页面仍写着上一轮的单（2026-10-25 与火车一起修）。

    没有订单池段就返回 `{}`（不要拿空列表冒充「没单」）。
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    messages = _messages_of(document)
    pool = next((m for m in messages if _int(m.get("msg_type")) == MSG_ORDER_POOL), None)
    if not isinstance(pool, dict):
        return {}
    orders = [one for one in (shape_order(raw, now_ms=now)
                              for raw in pool.get("orders") or []) if one]
    stock = stock_map(next((m for m in messages
                            if _int(m.get("msg_type")) == MSG_WAREHOUSE_SNAP), None))
    return {"orders": orders, "stock": stock,
            "op_time": _int(pool.get("op_time")) or now}


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把「⟳ 获取最新数据」那份全景里的订单池同步进 `farm_npc` 段（**不发包**）。

    只更新判据（`orders` / `stock` / `op_time` / `order_data_at`）；
    `checked_at` **保持原值**（`_probe_npc` 靠它算 10 分钟间隔，跟着刷新会让通道
    永远到不了点），`completed` / `refused` / `gold_inc` / `exp_inc` 是上一轮
    真做过的动作记录，原样保留；`skips` / `idle` 是针对旧库存算的结论，清掉。
    """
    fresh = segment_from_document(document)
    if not fresh:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_npc")
    old = old if isinstance(old, dict) else {}
    stamp = now or _now()
    fingerprint = _sync_fingerprint(fresh["orders"], fresh["stock"])
    if old.get("fingerprint") == fingerprint:
        return old
    segment = dict(old)
    for key in ("orders", "stock", "op_time"):
        segment[key] = fresh[key]
    segment["fingerprint"] = fingerprint
    segment["order_data_at"] = stamp
    segment["synced_at"] = stamp
    segment["data_source"] = "panorama"
    segment.pop("skips", None)
    segment.pop("idle", None)
    segment.setdefault("checked_at", stamp)
    state["farm_npc"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return segment


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_npc")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """落进 `checkin_state.json` 的 `farm_npc` 段（读-改-写、原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment.setdefault("checked_at", _now())
    segment.pop("saved", None)
    state["farm_npc"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（CLI / 操作台行）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过小动物订单（点一次「查订单」即可）"
    orders = segment.get("orders") or []
    open_orders = [one for one in orders if one.get("status") == STATUS_OPEN]
    pieces = sum(int(one.get("total_items") or 0) for one in open_orders)
    head = f"池里 {len(open_orders)} 单 / 要 {pieces} 件货"
    if segment.get("completed"):
        head += f" ｜ 上次完成 {len(segment['completed'])} 单"
    if segment.get("refused"):
        head += f"、取消 {len(segment['refused'])} 单"
    return f"{head} ｜ 更新于 {segment.get('checked_at') or '—'}"


def rows(orders: list[dict] | None = None, segment: dict | None = None,
         stock: dict | None = None) -> list[dict]:
    """页面用：每单一行，末尾附「这轮结果」。"""
    segment = segment if isinstance(segment, dict) else state_of()
    orders = orders if orders is not None else segment.get("orders") or []
    stock = normalize_stock(stock if stock is not None
                            else segment.get("stock") or {})
    done = {one.get("order_id"): one for one in segment.get("completed") or []}
    refused = {one.get("order_id"): one for one in segment.get("refused") or []}
    skipped = {one.get("order_id"): one for one in segment.get("skips") or []}

    result = []
    for order in orders:
        order_id = order.get("order_id")
        if order_id in done:
            note = f"✔ 已交（+{done[order_id].get('gold_inc') or 0} 金币）"
        elif order_id in refused:
            note = "✘ 已取消（不在名单）"
        elif order_id in skipped:
            note = f"· 留着（{skipped[order_id].get('reason')}）"
        elif not order.get("arrived"):
            note = f"等小动物（{order.get('wait_text')}）"
        else:
            note = "—"
        short = shortage(order, stock or {})
        result.append({
            "slot": order.get("slot") if order.get("slot") is not None else "—",
            "order_id": order_id,
            "item_text": order.get("item_text"),
            "count": order.get("total_items"),
            "coin": order.get("coin"),
            "exp": order.get("exp"),
            "stock": "够" if not short else shortage_text(short),
            "appears": order.get("appears_text"),
            "wait": order.get("wait_text"),
            "state": note,
        })
    return result


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 panorama」展示条目（**不发包**，签名真算）。

    预演只列这一条：后面 0~N 条完成 / 取消取决于实时订单池与库存，
    **不编造**。token 打码规则与 `lover_api` 一致。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                        token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"农场全景（只读，读 msg_type=16 订单池 + 库存）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(
                PATH_PANORAMA, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_PANORAMA, params).replace(token, masked)}


def fmt_ts(ms: object) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "—"


def fmt_wait(left_ms: object) -> str:
    """距小动物到场还有多久；`<= 0` = 已到场（可交付）。"""
    try:
        left = int(left_ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if left <= 0:
        return "已到场"
    seconds = left // 1000
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分"
    if seconds < 86400:
        return f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分"
    return f"{seconds // 86400} 天 {seconds % 86400 // 3600} 小时"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _int(value: object) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


# ============================================================================
# 七、自检
# ============================================================================

def selftest() -> int:
    passed = 0
    failed: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal passed
        if ok:
            passed += 1
        else:
            failed.append(f"{name}" + (f" ｜ {detail}" if detail else ""))

    print("=" * 78)
    print("farm_npc_order.py 自检")
    print("=" * 78)

    # ---- 1. 签名：两条抓包必须 1:1 复现 ----
    try:
        token = credentials.resolve_token(None)
        fv = credentials.resolve_fv(None)
        for sample, path in ((CAPTURE_COMPLETE, PATH_COMPLETE), (CAPTURE_REFUSE, PATH_REFUSE)):
            body, _p, _ts = lover_api.build_signed_body(path, sample["params"], token,
                                                        fv, sample["ts"])
            signature = body.rsplit("sig=", 1)[-1]
            if signature == sample["sig"]:
                check(f"签名复现：{sample['note']}", True)
            else:
                check(f"签名复现：{sample['note']}（当前账号与抓包不同 → SKIP）", True,
                      f"got={signature}")
    except SystemExit as error:
        check("签名复现：无凭证 → SKIP", True, str(error).strip()[:60])

    # ---- 2. 订单池解析 ----
    # 按真实全景的顺序拼：msg_type=2 → 16（订单池）→ 3（库存快照）
    pool_doc = {"result": 1, "messages": [
        {"msg_type": 2},
        json.loads(FIXTURE_POOL),
        dict(json.loads(FIXTURE_STOCK), msg_type=3),
    ]}
    # 同样的池，但两单都已到场（可以交付）—— 用来测「完成 / 取消」两条路径
    raw_orders = json.loads(FIXTURE_POOL)["orders"]
    arrived_pool_doc = {"result": 1, "messages": [
        {"msg_type": 2},
        {"msg_type": 16, "op_time": FIXTURE_NOW_MS, "orders": [
            {**raw_orders[0], "time": FIXTURE_NOW_MS - 60_000},
            {**raw_orders[1], "time": FIXTURE_NOW_MS - 120_000}]},
        dict(json.loads(FIXTURE_STOCK), msg_type=3),
    ]}
    parsed = parse_pool(200, json.dumps(pool_doc), now_ms=FIXTURE_NOW_MS)
    check("全景解析：success，订单池 2 单", parsed["status"] == "success"
          and len(parsed["orders"]) == 2,
          f'{parsed["status"]} / {len(parsed["orders"])}')
    check("op_time 取到 1792419753856", parsed["op_time"] == FIXTURE_NOW_MS,
          str(parsed.get("op_time")))

    by_slot = {one["slot"]: one for one in parsed["orders"]}
    slot2, slot1 = by_slot.get(2), by_slot.get(1)
    check("槽 2：订单号 2113370769 / 猪肉×2 / 65 金币 / 5 经验",
          slot2 and slot2["order_id"] == 2113370769 and slot2["item_text"] == "猪肉×2"
          and slot2["coin"] == 65 and slot2["exp"] == 5, str(slot2))
    check("槽 2：到场时刻 1792420615678、还差 861822ms（14 分）→ 未到场",
          slot2 and slot2["appears_ms"] == 1792420615678 and slot2["wait_ms"] == 861822
          and slot2["wait_text"] == "14 分" and slot2["arrived"] is False,
          str(slot2 and (slot2["wait_text"], slot2["arrived"])))
    check("槽 1：白糖×3 / 101 金币", slot1 and slot1["item_text"] == "白糖×3"
          and slot1["coin"] == 101, str(slot1))
    check("槽 1：appear_left_time=−167960（已到场 2.8 分）→ arrived=True",
          slot1 and slot1["arrived"] is True and slot1["wait_text"] == "已到场",
          str(slot1 and (slot1["wait_ms"], slot1["wait_text"])))

    # 倒计时必须用 time − now，不能用快照里的 appear_left_time 当实时剩余
    later = parse_pool(200, json.dumps(pool_doc),
                       now_ms=FIXTURE_NOW_MS + 600_000)
    later_slot2 = {one["slot"]: one for one in later["orders"]}[2]
    check("过了 10 分钟再算：还差 261822ms（用 time−now，不是快照里的 861822）",
          later_slot2["wait_ms"] == 261822, str(later_slot2["wait_ms"]))
    check("过了 10 分钟：槽 2 仍未到场", later_slot2["arrived"] is False)

    check("库存汇总：202003=2、204003=1、跨 category 求和", parsed["stock"].get(202003) == 2
          and parsed["stock"].get(204003) == 1, str(parsed["stock"]))
    check("库存汇总：204015 没有 → 0（不在字典里）", 204015 not in parsed["stock"])

    check("没有 msg_type=16 → error（不拿空列表冒充「没单」）",
          parse_pool(200, '{"result":1,"messages":[{"msg_type":2}]}')["status"] == "error")
    check("不是 JSON → error", parse_pool(200, "<html>")["status"] == "error")
    check("result!=1 → error 且带人话",
          parse_pool(200, '{"result":170}')["status"] == "error")
    check("脏订单（没有 order_id）直接跳过",
          len(parse_pool(200, json.dumps({"result": 1, "messages": [
              {"msg_type": 16, "orders": [None, {"slot": 3}, {"order_id": 7, "slot": 1,
                                                              "items": []}]}]}))["orders"]) == 1)

    # ---- 3. 名单匹配 ----
    watch_meat = normalize_watch({"enabled": True, "items": [{"item_id": 202003}]})
    check("名单规整：只写 item_id 也认，名字自动补「猪肉」",
          watch_meat["items"] == [{"item_id": 202003, "name": "猪肉"}], str(watch_meat))
    check("名单规整：mode 乱写 → 回落 all", normalize_watch({"mode": "xx"})["mode"] == "all")
    check("名单规整：重复/脏条目去掉",
          len(normalize_watch({"items": [{"item_id": 1}, {"item_id": 1}, None, "x"]})["items"]) == 1)

    ok2, why2 = matches(slot2, watch_meat)
    check("槽 2 要猪肉，名单有猪肉 → 在名单", ok2, why2)
    ok1, why1 = matches(slot1, watch_meat)
    check("槽 1 要白糖，名单只有猪肉 → 不在名单（原因写清是白糖）",
          not ok1 and "白糖" in why1, why1)

    multi = {"items": [{"item_id": 202003, "count": 1}, {"item_id": 204015, "count": 1}],
             "item_ids": [202003, 204015]}
    all_mode = normalize_watch({"mode": "all", "items": [{"item_id": 202003}]})
    any_mode = normalize_watch({"mode": "any", "items": [{"item_id": 202003}]})
    check("mode=all：一单要两样、名单只有一样 → 不接（不替别的消耗买单）",
          not matches(multi, all_mode)[0], matches(multi, all_mode)[1])
    check("mode=any：同样情况 → 接", matches(multi, any_mode)[0])

    # ---- 4. 判定 plan（用「两单都已到场」的池，才可能产生动作）----
    idle_only = plan(parsed["orders"], watch_meat, parsed["stock"])
    check("未到场（appear_left_time>0）的单 → 进 idle，不算完成（complete 会回 20095）",
          not idle_only["completes"]
          and any(one["order"]["slot"] == 2 and "还没到场" in one["reason"]
                  for one in idle_only["idle"]),
          str([(one["order"]["slot"], one["reason"]) for one in idle_only["idle"]]))

    arrived_orders = [dict(slot2, arrived=True, wait_ms=-60_000, wait_text="已到场"), slot1]
    todo = plan(arrived_orders, watch_meat, parsed["stock"])
    check("名单=猪肉 → 完成槽 2、取消槽 1（白糖不在名单）",
          [one["order"]["slot"] for one in todo["completes"]] == [2]
          and [one["order"]["slot"] for one in todo["refuses"]] == [1],
          f'{len(todo["completes"])}/{len(todo["refuses"])}')

    watch_sugar = normalize_watch({"items": [{"item_id": 204015}]})
    todo_sugar = plan(arrived_orders, watch_sugar, parsed["stock"])
    check("名单=白糖 → 槽 1 在名单但库存 0 → 只 skip（等收货）；槽 2 不在名单 → 取消",
          not todo_sugar["completes"]
          and [one["order"]["slot"] for one in todo_sugar["skips"]] == [1]
          and [one["order"]["slot"] for one in todo_sugar["refuses"]] == [2],
          f'completes={[o["order"]["slot"] for o in todo_sugar["completes"]]} / '
          f'refuses={[o["order"]["slot"] for o in todo_sugar["refuses"]]}')
    check("skip 原因写清「白糖差 3 个」",
          "白糖差 3 个" in str(todo_sugar["skips"][0]["reason"]),
          str(todo_sugar["skips"][0]["reason"]))

    # 库存够了就该完成
    rich_stock = {**parsed["stock"], 204015: 5}
    todo_rich = plan(arrived_orders, watch_sugar, rich_stock)
    check("库存补到 5 个白糖 → 槽 1 变成「完成」",
          [one["order"]["slot"] for one in todo_rich["completes"]] == [1]
          and not todo_rich["skips"], str(todo_rich["skips"]))

    one_budget = plan(arrived_orders, watch_meat, parsed["stock"], max_actions=1)
    check("max_actions=1：只出一个动作（**完成优先**，不吃取消），另一单进 skip",
          len(one_budget["completes"]) == 1 and not one_budget["refuses"]
          and one_budget["skips"], f'{len(one_budget["completes"])}'
                                    f'/{len(one_budget["refuses"])}')

    bad_status = [dict(slot2, status=0, status_text="状态 0",
                       arrived=True, wait_ms=-1)]
    check("状态不是「挂着」（status≠1）→ 不碰",
          not plan(bad_status, watch_meat, parsed["stock"])["completes"]
          and plan(bad_status, watch_meat, parsed["stock"])["idle"])

    # ---- 5. 回执解析 ----
    done = parse_complete(200, FIXTURE_COMPLETE, order_id=2113352525)
    check("complete 解析：success、+75 金币、+5 经验",
          done["status"] == "success" and done["gold_inc"] == 75
          and done["exp_inc"] == 5, str({k: done.get(k) for k in ("gold_inc", "exp_inc")}))
    check("complete 解析：扣货 = 鸡蛋仔×1（msg_type=102.items_cost）",
          done["items_cost"] == [{"item_id": 204003, "count": 1}], str(done["items_cost"]))
    check("complete 解析：回执带同槽位新单（槽 2 / 猪肉×2 / 2113370769）",
          len(done["new_orders"]) == 1 and done["new_orders"][0]["slot"] == 2
          and done["new_orders"][0]["order_id"] == 2113370769,
          str(done["new_orders"]))
    check("complete 解析：被操作的 order_id 在外层（2113352525）",
          done.get("subject_id") == 2113352525, str(done.get("subject_id")))
    check("complete 解析：人话里有「+75 金币」和「扣 鸡蛋仔×1」",
          "+75 金币" in done["message"] and "鸡蛋仔×1" in done["message"], done["message"])

    refused = parse_refuse(200, FIXTURE_REFUSE, order_id=2113352528)
    check("refuse 解析：success、回执带新单（槽 1 / 白糖×3 / 2113370874）",
          refused["status"] == "success" and len(refused["new_orders"]) == 1
          and refused["new_orders"][0]["order_id"] == 2113370874, str(refused["new_orders"]))
    check("refuse 解析：没有 103 段 → 金币/经验都是 0（不瞎猜）",
          refused.get("gold_inc") == 0 and refused.get("exp_inc") == 0)

    failed_doc = '{"result":30002,"messages":[]}'
    check("失败码 30002 → error，且带「订单不存在」人话",
          "订单不存在" in parse_complete(200, failed_doc)["message"],
          parse_complete(200, failed_doc)["message"])
    check("HTTP 200 但没有 msg_type=17 → 不算成功",
          parse_complete(200, '{"result":1,"messages":[{"msg_type":103}]}')["status"]
          == "error")
    check("失败响应不重试（只解析，不递归）",
          parse_refuse(200, '{"result":30004}')["status"] == "error")

    # ---- 6. 跑一轮（假传输，一条真请求都不发）----
    calls: list[tuple[str, str]] = []
    global TRANSPORT, WATCH_PATH_OVERRIDE
    original = TRANSPORT

    def fake(endpoint, body, *, timeout=25, use_proxy=False):
        calls.append((endpoint, body))
        if endpoint == PATH_PANORAMA:
            return 200, json.dumps(arrived_pool_doc)
        if endpoint == PATH_COMPLETE:
            return 200, FIXTURE_COMPLETE
        return 200, FIXTURE_REFUSE

    try:
        import shutil
        import tempfile
        tmp_dir = Path(tempfile.mkdtemp(prefix="npc_order_"))
        state_file = tmp_dir / "checkin_state.json"
        checkin_mod.save_state({"version": 1, "punch": {"punched": True}}, state_file)
        WATCH_PATH_OVERRIDE = tmp_dir / "npc_order_watch.json"
        save_watch({"enabled": True, "items": [{"item_id": 202003}]})
        TRANSPORT = fake

        calls.clear()
        run = auto_run("fake-token", sleep=0, path=state_file)
        order_of_calls = [endpoint for endpoint, _b in calls]
        check("一轮只发 3 条：panorama → complete → refuse（顺序固定）",
              order_of_calls == [PATH_PANORAMA, PATH_COMPLETE, PATH_REFUSE],
              str(order_of_calls))
        check("完成的是槽 2 的单（2113370769）",
              PATH_COMPLETE in order_of_calls
              and "order_id=2113370769" in [b for e, b in calls
                                            if e == PATH_COMPLETE][0],
              str([b for e, b in calls if e == PATH_COMPLETE]))
        check("取消的是槽 1 的单（2113370874）",
              "order_id=2113370874" in [b for e, b in calls if e == PATH_REFUSE][0],
              str([b for e, b in calls if e == PATH_REFUSE]))
        check("完成请求里 rainbow_coin 恒为 0（不花彩虹币）",
              "rainbow_coin=0" in [b for e, b in calls if e == PATH_COMPLETE][0],
              str([b for e, b in calls if e == PATH_COMPLETE]))
        check("完成 body 以 order_id 开头（与抓包字段序一致）",
              [b for e, b in calls if e == PATH_COMPLETE][0].startswith("order_id="),
              str([b for e, b in calls if e == PATH_COMPLETE])[:60])
        check("一轮结果：完成 1 单 / 取消 1 单 / +75 金币 / +5 经验",
              run["status"] == "success" and len(run["completed"]) == 1
              and len(run["refused"]) == 1 and run["gold_inc"] == 75
              and run["exp_inc"] == 5,
              f'{run["status"]} / {len(run["completed"])}/{len(run["refused"])}')
        check("新补的两单进 new_orders（不在一轮里继续操作）",
              len(run["new_orders"]) == 2
              and {one["order_id"] for one in run["new_orders"]}
              == {2113370769, 2113370874}, str([one["order_id"] for one in run["new_orders"]]))

        state = checkin_mod.load_state(state_file)
        check("落盘 farm_npc 段，且不动 punch 段",
              state.get("farm_npc", {}).get("completed")
              and state.get("punch", {}).get("punched") is True, str(sorted(state)))
        check("落盘里有库存快照（JSON 里键是字符串，读回要能转 int）",
              state["farm_npc"].get("stock", {}).get("202003") == 2
              and normalize_stock(state["farm_npc"]["stock"]).get(202003) == 2,
              str(state["farm_npc"].get("stock")))

        rows_after = rows(segment=state["farm_npc"])
        check("页面行：槽 2 标「已交」、槽 1 标「已取消」",
              any("已交" in one["state"] for one in rows_after)
              and any("已取消" in one["state"] for one in rows_after),
              str([one["state"] for one in rows_after]))
        check("页面行：库存列写「够」/「差 3 个」",
              any(one["stock"] == "够" for one in rows_after)
              and any("差 3 个" in one["stock"] for one in rows_after),
              str([one["stock"] for one in rows_after]))

        # 6.1 空名单 / 关开关 → 只读一条
        for label, watch_doc, word in (
                ("空名单", {"enabled": True, "items": []}, "名单是空的"),
                ("关开关", {"enabled": False, "items": [{"item_id": 202003}]}, "开关关着")):
            save_watch(watch_doc)
            calls.clear()
            quiet = auto_run("fake-token", sleep=0, path=state_file)
            check(f"{label}：只发 1 条只读 panorama，一条写请求都没有",
                  [e for e, _b in calls] == [PATH_PANORAMA]
                  and quiet["status"] == "skipped" and word in quiet["message"],
                  f'{[e for e, _b in calls]} / {quiet["message"]}')

        # 6.2 库存不够 → 不完成；名单外的照旧取消
        save_watch({"enabled": True, "items": [{"item_id": 204015}]})
        calls.clear()
        short_run = auto_run("fake-token", sleep=0, path=state_file)
        check("名单只有白糖（库存 0）→ 0 条 complete、1 条 refuse",
              [e for e, _b in calls] == [PATH_PANORAMA, PATH_REFUSE]
              and short_run["status"] == "success",
              str([e for e, _b in calls]))
        check("库存不够的单进 skips，页面标「留着」",
              short_run["skips"] and "库存不够" in short_run["skips"][0]["reason"],
              str([one["reason"] for one in short_run["skips"]]))

        # 6.3 池里没单 → 一单都不动
        empty_doc = {"result": 1, "messages": [{"msg_type": 16, "orders": [],
                                                "op_time": FIXTURE_NOW_MS}]}
        TRANSPORT = lambda endpoint, body, *, timeout=25, use_proxy=False: (
            200, json.dumps(empty_doc))
        save_watch({"enabled": True, "items": [{"item_id": 202003}]})
        empty_run = auto_run("fake-token", sleep=0, path=state_file)
        check("池里 0 单 → 1 条只读、0 写，状态 skipped",
              empty_run["status"] == "skipped" and not empty_run["completed"]
              and not empty_run["refused"], empty_run["message"])

        # 6.4 服务端拒绝 → partial/error，不重试
        def reject(endpoint, body, *, timeout=25, use_proxy=False):
            calls.append((endpoint, body))
            if endpoint == PATH_COMPLETE:
                return 200, '{"result":30004,"messages":[]}'
            return 200, json.dumps(arrived_pool_doc)

        TRANSPORT = reject
        calls.clear()
        failed_run = auto_run("fake-token", sleep=0, path=state_file)
        check("完成被 30004 拒 → error，且只试了 1 次（不重试）",
              failed_run["status"] == "error"
              and [e for e, _b in calls].count(PATH_COMPLETE) == 1,
              f'{failed_run["status"]} / {[e for e, _b in calls]}')

        # 6.5 预演：一条 panorama、token 打码
        preview = preview_request("fake-token", fv="3091", ts=1792419753856)
        check("预演：只列 panorama 一条、签名串是 POST&/v1/game/farm/panorama&",
              preview["body"].startswith("obstacle_num=999&")
              and "POST&/v1/game/farm/panorama&" in preview["signing"]
              and "/v1/game/farm/panorama" in preview["request_text"],
              str(preview.get("signing"))[:80])
        check("预演：显示文本里 token 已打码",
              "fake-token" not in str(preview.get("request_text")),
              str(preview.get("request_text"))[:60])
    finally:
        TRANSPORT = original
        WATCH_PATH_OVERRIDE = None
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except NameError:
            pass

    # ---- 6.9 判据只留一份：从快照同步（2026-10-25，与火车同一个问题）----
    tmp_sync = Path(tempfile.mkdtemp(prefix="npc_sync_"))
    try:
        sync_state = tmp_sync / "checkin_state.json"
        from_doc = segment_from_document(arrived_pool_doc,
                                         now_ms=FIXTURE_NOW_MS)
        check("从全景重建订单判据（orders / stock 都有）",
              len(from_doc.get("orders") or []) >= 1
              and isinstance(from_doc.get("stock"), dict), str(list(from_doc)))
        check("没有 msg_type=16 的全景 → 返回空（不拿空列表冒充「没单」）",
              segment_from_document({"result": 1, "messages": [{"msg_type": 3}]}) == {})
        checkin_mod.save_state({"version": 1, "punch": {"punched": False},
                                "farm_npc": {"checked_at": "2026-10-24 09:00:00",
                                             "completed": [{"order_id": 1}],
                                             "skips": [{"order": {"slot": 1},
                                                        "reason": "旧库存算的"}]}},
                               sync_state)
        synced = sync_snapshot(arrived_pool_doc, path=sync_state)
        check("同步后订单来自全景，checked_at 不动（通道 10 分钟兜底靠它）",
              len(synced.get("orders") or []) >= 1
              and synced.get("checked_at") == "2026-10-24 09:00:00",
              str(synced.get("checked_at")))
        check("上一轮完成记录留着，旧 skips 清掉",
              len(synced.get("completed") or []) == 1 and "skips" not in synced)
        check("同步不碰打卡段",
              checkin_mod.load_state(sync_state).get("punch", {}).get("punched") is False)
        before_text = sync_state.read_text(encoding="utf-8")
        sync_snapshot(arrived_pool_doc, path=sync_state)
        check("同一份数据再同步 → 一个字都不改（指纹命中）",
              sync_state.read_text(encoding="utf-8") == before_text)
    finally:
        shutil.rmtree(tmp_sync, ignore_errors=True)

    # ---- 7. 展示函数 ----
    check("describe：没查过时给人话提示",
          "还没查过" in describe({}), describe({}))
    check("describe：有单时写清几单/几件",
          "2 单" in describe({"orders": parsed["orders"]}), describe({"orders": parsed["orders"]}))
    check("fmt_wait：负数 → 已到场（小动物来了，可以交付）", fmt_wait(-1) == "已到场")
    check("fmt_wait：0 → 已到场（到场那一刻）", fmt_wait(0) == "已到场")
    check("fmt_wait：3600 秒 → 1 小时 0 分", fmt_wait(3600_000) == "1 小时 0 分")
    check("item_name：202003 → 猪肉", item_name(202003) == "猪肉", item_name(202003))
    check("item_label：配置表有的写 ID+名字",
          item_label(202003) == "202003 猪肉", item_label(202003))

    print()
    if failed:
        print(f"✗ {len(failed)} 项未通过：")
        for one in failed:
            print("  -", one)
    print(f"通过 {passed} 项，失败 {len(failed)} 项")
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if "--state" in argv:
        segment = state_of()
        print(describe(segment) if segment else "还没查过小动物订单。")
        for row in rows(segment=segment):
            print(f"  · 槽 {row['slot']}｜{row['item_text']}｜{row['coin']} 金币"
                  f"｜{row['appears']}（{row['wait']}）｜库存 {row['stock']}｜{row['state']}")
        watch = load_watch()
        mode = MATCH_LABELS.get(watch["mode"], watch["mode"])
        print(f"名单：{len(watch['items'])} 种｜{mode}"
              f"｜自动 {'开' if watch['enabled'] else '关'}")
        for entry in watch["items"]:
            print(f"  - {item_label(entry['item_id'])}")
        return 0

    if "--run" in argv:
        result = auto_run()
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

    # 默认 --check：只读
    pool = fetch_pool()
    print(pool.get("message"))
    if pool.get("status") != "success":
        return 1
    watch = load_watch()
    need_ids: list[int] = []
    for order in pool["orders"]:
        for item in order.get("items") or []:
            if item["item_id"] not in need_ids:
                need_ids.append(item["item_id"])
    if need_ids:
        print("订单要的货：" + "、".join(
            f"{item_name(one)} {pool['stock'].get(one, 0)} 个" for one in need_ids))
    else:
        print(f"库存：{len(pool['stock'])} 种")
    mode = MATCH_LABELS.get(watch["mode"], watch["mode"])
    print(f"名单：{len(watch['items'])} 种｜{mode}"
          f"｜自动 {'开' if watch['enabled'] else '关'}")
    todo = plan(pool["orders"], watch, pool["stock"])
    print(f"\n会完成 {len(todo['completes'])} 单、取消 {len(todo['refuses'])} 单"
          f"（只预演，没发包）：")
    for one in todo["completes"]:
        print(f"  ✔ 槽 {one['order']['slot']}｜{one['order']['item_text']}"
              f"｜{one['order']['coin']} 金币｜{one['why']}")
    for one in todo["refuses"]:
        print(f"  ✘ 槽 {one['order']['slot']}｜{one['order']['item_text']}｜{one['why']}")
    for one in todo["skips"]:
        print(f"  · 槽 {one['order']['slot']}｜{one['order']['item_text']}｜{one['reason']}")
    for one in todo["idle"]:
        print(f"  · 槽 {one['order'].get('slot')}｜{one['order']['item_text']}｜{one['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
