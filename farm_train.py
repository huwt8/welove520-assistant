#!/usr/bin/env python3
"""农场「火车」—— **车厢状态监控** + **自动领奖** + **自动装箱** + **按车厢需求自动生产**。

从哪来
------
抓包 38053 / 38054 / 38055（2026-10-19 22:13:55~58，连点三次「领取」）::

    POST https://sweet.api.welove520.com/v1/game/farm/train/collect
    train_item_id=700201&slots=700201:1&access_token=…&fv=3091&ts=1792419237124
      &sig=e103d31b90420f4767bb0d512a6d7a70
    → {"result":1,"messages":[
         {"msg_type":127,"train_list":[…],"farm_id":"985100000000001"},
         {"msg_type":102,"warehouses":[{"category":2,
            "items_inc":[{"item_id":905003,"count":1}]}]}]}

三条 sig 都已 1:1 复现（`--selftest` 里回归），所以能离线算签名、纯发包，
不需要 App / 模拟器 / 游戏进程。

状态从哪读
----------
**不额外发查询**：进农场那份 `/v1/game/farm/panorama` 的第 24 段
（`messages[23]`）就是 `msg_type=127`：整份 `train_list` + 每节车厢的
`box_status`；同一份全景的 `msg_type=3` 还给出仓库库存。
所以一轮只要 **1 条只读 panorama**。

状态值（客户端 bundle 里的枚举，逐字对齐）
------------------------------------------
::

    TRAIN_STATUS:     { NO_FULL: 0, SEND: 1, WAIT_COLLECT: 2 }
    TRAIN_BOX_STATUS: { EMPTY: 0, LOADED: 1, WAIT_COLLECT: 2 }

也就是用户说的那套：

* **列车**：0 = 未装满（还能装）、1 = 已发车（在路上）、2 = 等待取货（可领）；
* **车厢**：0 = 未装箱、1 = 已装箱、2 = 可以领取奖励。

客户端 `IsoTrain.updateBoxStatus()` 的分支就是这个判据：只有
`train_status == WAIT_COLLECT` 时才会把车厢画成「领奖盒」并
`initTrainPrizeUI(item_id)`；`box_status == WAIT_COLLECT` 才允许点领取。

`slots` 参数的格式
------------------
**`<train_item_id>:<slot>`**，多节车厢用英文逗号拼接（客户端
`sendCollectPrizeRequest` 就是 `e + ":" + i[n]` 再 `toString()`）::

    slots=700201:1,700201:2,700201:3      # 一次领完这一列的三节

所以自动领奖是**一列一条请求**，不是一箱一条。

装箱：`train/containerize`
--------------------------
客户端 `TrainManager.load(slot, rainbow_coin, train_item_id)`::

    {"containerized_farm_id": <自己的 farm_id>, "slot": <车厢号>,
     "rainbow_coin": 0, "train_item_id": <列车>}

`containerized_farm_id` 取**同一份全景**里 `msg_type=127.farm_id`
（不用外部配置，不会和当前账号错位）。`rainbow_coin` 恒为 `0`：与
`tryLoad()` 里「货够就直接装」的分支一致，**缺货在本地拦下，绝不花彩虹币补齐**。

⚠ 装箱**没有抓包**：参数名取自客户端 bundle（`train/containerize` 调用点逐字）；
2026-10-19 22:45 用本账号真发了一条「货不够」的请求，服务端回
`{"result":20121,"error_msg":"物品不足"}` —— 说明**参数结构是对的**，只是库存不足
（204001 面包库存 1、车厢要 6）。`20121` 因此进错误码表。

自动生产：车厢需求**临时顶掉物品上限**
--------------------------------------
用户的原话：「单车厢需求物品量可能超过设定的物品上限，此时检测到火车需求商品时
物品量上限暂时以生产到车厢需求量为上限」。

所以这里调 `store_policy.plan_production(..., demand_cap="demand")`：demand
分支的封顶从「`min(缺口, max_count)`」换成「缺口本身」。举例：某件物品你设的上限是
2，而这一节车厢要 6 —— 按上限排就永远凑不满，整列车卡死；按车厢需求排才能装满。

日常补货（`plan_fill`）仍然走用户设的上限，**不受影响**：上限只在「车厢等着装」的
这几件东西上临时让位。

一轮只动开局快照
----------------
领取完一列车的**最后一节**后，服务端会**立刻给这列车换一整单新需求**（38055：
领完 slot3，700201 的三节车厢全变成 204001×6 / 204001×6 / 201006×6，全 `box_status=0`）。
所以：

* 同一列车本轮**领了奖就不再装它的箱**（新需求是另一批货，拿旧快照去装会发错请求）；
* 新需求留到下一轮 —— 10 分钟一轮，不需要追。

名单与开关
----------
`data/accounts/<id>/train_watch.json`::

    {"enabled": true,        # 总开关：关掉 = 只监控，一条写请求都不发
     "auto_load": true,      # 自动装箱（消耗仓库里的货）
     "auto_produce": true,   # 车厢缺货时自动排产 / 补种
     "max_loads": 12,        # 单轮最多装几节（防服务端异常时无限扩张）
     "items": []}            # 空 = 车厢要什么装什么；非空 = 只装名单里的物品

⚠ 与市场 / 小动物名单语义不同：**这里空名单 = 不限**。
理由：车厢需求是服务端随机给的，每次都手动维护名单等于每次都要人看；而装车本身
是正收益（每节 +27~120 经验、+27~90 金币）。要保护某几件稀有货，就把它们之外
想要的填进名单，或直接把 `auto_load` 关掉。

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_train` 段（读-改-写、原子写），
`farm_signin` / `farm_giftbox` / `farm_ad` / `farm_nest` / `farm_market` /
`farm_npc` / `punch` / `tree` 原样保留。

命令行
------
    python farm_train.py --check          # 只读：拉全景，打印三列车与每节车厢状态
    python farm_train.py --run            # 真跑一轮：领奖 → 装箱 → 缺货排产
    python farm_train.py --state          # 看上次落盘（不发包）
    python farm_train.py --watch          # 打印名单与开关（不发包）
    python farm_train.py --selftest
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

#: 全景（唯一带 `msg_type=127` 火车段的只读接口；客户端每次进农场都会拉）
PATH_PANORAMA = "/v1/game/farm/panorama"
#: 装一节车厢（写）
PATH_LOAD = "/v1/game/farm/train/containerize"
#: 领一列车的奖励（写；`slots` 可一次传多节）
PATH_COLLECT = "/v1/game/farm/train/collect"

#: 全景请求参数（与其余农场模块逐字节一致）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1

MSG_TRAIN = 127           # 火车整份状态（panorama 里也有；写接口回执同样带）
MSG_WAREHOUSE = 102       # 仓库（items_inc 领到的奖 / items_cost 装走的货）
MSG_BASIC_INFO = 103      # 金币 / 经验增量（领取时不一定有，见下）
MSG_WAREHOUSE_SNAP = 3    # 全景里的仓库快照（库存）

#: 列车状态（客户端 `cc.engine.TRAIN_STATUS`）
TRAIN_STATUS = {0: "未装满", 1: "已发车", 2: "等待取货"}
TRAIN_NO_FULL = 0
TRAIN_SEND = 1
TRAIN_WAIT_COLLECT = 2

#: 车厢状态（客户端 `cc.engine.TRAIN_BOX_STATUS`）
BOX_STATUS = {0: "未装箱", 1: "已装箱", 2: "可领奖"}
BOX_EMPTY = 0
BOX_LOADED = 1
BOX_WAIT_COLLECT = 2

#: 服务端返回码 → 人话
RESULT_NOTES = {
    160: "签名不对（endpoint 传错时会出现）",
    170: "token 失效",
    1201: "农场侧未初始化",
    20121: "物品不足（这一节车厢要的货不够，先攒货 / 排产）",
    30001: "参数不对（slot / train_item_id 抄错？）",
    30004: "条件不满足（车厢状态变了？先重拉一次全景）",
}

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.4
#: 单轮最多装几节车厢（3 列车 × 3 节 = 9，留余量）
DEFAULT_MAX_LOADS = 12
#: 单轮最多排几个生产任务（工厂一锅 / 农田一批都算一个）
DEFAULT_MAX_TASKS = 6

#: 名单文件默认值。⚠ `items` 空 = **不限**（与市场 / 小动物相反，理由见模块头）
WATCH_DEFAULTS: dict = {"enabled": True, "auto_load": True, "auto_produce": True,
                        "max_loads": DEFAULT_MAX_LOADS, "items": []}

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 测试钩子：名单路径覆盖（自检写临时文件，**绝不碰真账号的名单**）
WATCH_PATH_OVERRIDE: Path | None = None

#: 抓包签名回归样本（只存 params / ts / sig，不含 access_token）
CAPTURES_COLLECT = [
    {"params": {"train_item_id": "700201", "slots": "700201:1"},
     "ts": 1792419237124, "sig": "e103d31b90420f4767bb0d512a6d7a70",
     "note": "38053 · 22:13:57 领 slot1"},
    {"params": {"train_item_id": "700201", "slots": "700201:2"},
     "ts": 1792419237688, "sig": "e0ba0d1571f57cde193b536d6dd753ba",
     "note": "38054 · 22:13:57 领 slot2"},
    {"params": {"train_item_id": "700201", "slots": "700201:3"},
     "ts": 1792419238317, "sig": "e3262802c2e733a2528a11bed93a1a0e",
     "note": "38055 · 22:13:58 领 slot3"},
]

#: 38053 的原文响应（裁剪：127 整份 + 102 入库，值全部照抄）
FIXTURE_COLLECT = {
    "result": 1,
    "messages": [
        {
            "item_count": 0, "leave_time_left": 0, "item_id": 0, "enter_time_left": 0,
            "train_list": [
                {"back_time": 0, "train_status": 2, "depart_time": 0, "unlock_level": 0,
                 "skin_item_id": 0, "is_unlock": 1, "unlock_gold": 0,
                 "box_list": [
                     {"item_id": 905003, "count": 1, "slot": 1, "box_status": 0,
                      "user_id": "703688000000002", "second_item_id": 901007, "thank": 0,
                      "second_item_count": 1, "exp": 45, "status": 0, "coin": 27,
                      "farm_id": "985100000000001"},
                     {"item_id": 905001, "count": 1, "slot": 2, "box_status": 2,
                      "user_id": "703688000000003", "second_item_id": 913001, "thank": 0,
                      "second_item_count": 1, "exp": 45, "status": 0, "coin": 27,
                      "farm_id": "985100000000001"},
                     {"item_id": 905002, "count": 1, "slot": 3, "box_status": 2,
                      "user_id": "703688000000003", "second_item_id": 913001, "thank": 0,
                      "second_item_count": 1, "exp": 45, "status": 0, "coin": 27,
                      "farm_id": "985100000000001"},
                 ],
                 "train_item_id": 700201},
            ],
            "msg_type": MSG_TRAIN, "enter_time": 0, "coin": 0,
            "farm_id": "985100000000001",
        },
        {"warehouses": [{"category": 2,
                         "items_inc": [{"item_id": 901007, "count": 1},
                                       {"item_id": 905003, "count": 1}]}],
         "op_time": 1792419238971, "msg_type": MSG_WAREHOUSE,
         "farm_id": "985100000000001"},
    ],
}

#: 当前账号一次真实全景里的火车段（2026-10-19 22:44，领完奖后的新一单）
FIXTURE_SNAPSHOT = {
    "result": 1,
    "messages": [{
        "item_count": 0, "leave_time_left": 0, "item_id": 0, "enter_time_left": 0,
        "train_list": [
            {"back_time": 0, "train_status": 0, "depart_time": 0, "unlock_level": 0,
             "skin_item_id": 0, "is_unlock": 1, "unlock_gold": 0,
             "box_list": [
                 {"item_id": 204001, "count": 6, "slot": 1, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 101, "status": 0, "coin": 76, "farm_id": "0"},
                 {"item_id": 204001, "count": 6, "slot": 2, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 101, "status": 0, "coin": 76, "farm_id": "0"},
                 {"item_id": 201006, "count": 6, "slot": 3, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 120, "status": 0, "coin": 90, "farm_id": "0"},
             ],
             "train_item_id": 700201},
            {"back_time": 0, "train_status": 0, "depart_time": 0, "unlock_level": 0,
             "skin_item_id": 0, "is_unlock": 1, "unlock_gold": 0,
             "box_list": [
                 {"item_id": 201003, "count": 10, "slot": 1, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 48, "status": 0, "coin": 36, "farm_id": "0"},
                 {"item_id": 201003, "count": 10, "slot": 2, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 48, "status": 0, "coin": 36, "farm_id": "0"},
                 {"item_id": 204001, "count": 6, "slot": 3, "box_status": 0,
                  "user_id": "0", "second_item_id": 0, "thank": 0, "second_item_count": 0,
                  "exp": 101, "status": 0, "coin": 76, "farm_id": "0"},
             ],
             "train_item_id": 700202},
            {"back_time": 0, "train_status": 0, "depart_time": 0, "unlock_level": 25,
             "skin_item_id": 0, "is_unlock": 0, "unlock_gold": 14000, "box_list": [],
             "train_item_id": 700203},
        ],
        "msg_type": MSG_TRAIN, "enter_time": 0, "coin": 0,
        "farm_id": "985100000000001",
    }],
}

#: 全景里的仓库快照（只留本模块读的键，值来自同一次真实全景）
FIXTURE_STOCK = {
    "result": 1,
    "messages": [{
        "msg_type": MSG_WAREHOUSE_SNAP, "op_time": 1792421064099,
        "warehouses": [
            {"category": 1, "items": [{"item_id": 201006, "count": 3},
                                      {"item_id": 201003, "count": 6}]},
            {"category": 2, "items": [{"item_id": 204001, "count": 1}]},
        ],
    }],
}

#: 装箱被拒的原文（2026-10-19 22:45 真发，货不够）
FIXTURE_LOAD_SHORT = {"result": 20121, "error_msg": "物品不足"}


# ============================================================================
# 一、读：panorama → 三列车 + 每节车厢 + 库存（只读）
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
    """物品名；配置表没有就保留 ID（不编名字）。"""
    name = catalog_mod.get_catalog().name(item_id)
    return f"{name}" if name else f"{item_id}"


def item_label(item_id: object) -> str:
    """带 ID 的标签（页面下拉 / 日志用）。"""
    name = catalog_mod.get_catalog().name(item_id)
    return f"{item_id} {name}" if name else f"{item_id}（配置表没有这个 ID）"


def train_label(train_item_id: object) -> str:
    """列车名 —— 配置表里没有火车的名字，只写「列车 700201」。"""
    return f"列车 {train_item_id}"


def fmt_ts(ms: object) -> str:
    try:
        value = int(ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    return datetime.fromtimestamp(value / 1000).strftime("%m-%d %H:%M")


def fetch_panorama(token: str | None = None, *, fv: str | int | None = None,
                   ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                   use_proxy: bool = False, now_ms: int | None = None) -> dict:
    """拉一次全景 → 火车状态 + 库存。**只读**（客户端每次进农场都会拉这个）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "trains": [], "stock": {}, "farm_id": "", "op_time": None,
                "now_ms": now_ms or int(time.time() * 1000), "sent": 1, "ts": used_ts}
    result = parse_snapshot(status, text, now_ms=now_ms)
    result["ts"] = used_ts
    return result


def parse_snapshot(status: int, text: str, *, now_ms: int | None = None) -> dict:
    """全景响应 → `trains`（已解析）+ `stock` + `farm_id`。

    找不到 `msg_type=127` 时不算失败：`status="success"`、`trains=[]`，
    `message` 里说清「这份全景里没有火车段」—— 由调用方决定怎么提示。
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "trains": [], "stock": {}, "farm_id": "", "op_time": None,
                "now_ms": now, "sent": 1}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "trains": [], "stock": {}, "farm_id": "", "op_time": None,
                "now_ms": now, "sent": 1}

    code = _int(document.get("result"))
    messages = _messages_of(document)
    segment = next((m for m in messages if _int(m.get("msg_type")) == MSG_TRAIN), None)
    if code is not None and code != RESULT_OK and segment is None:
        return {"status": "error", "code": code,
                "message": f"服务端返回 {code} {_message_of(code)}".strip(),
                "trains": [], "stock": {}, "farm_id": "", "op_time": None,
                "now_ms": now, "sent": 1}
    if segment is None:
        return {"status": "success", "code": code,
                "message": "这份全景里没有火车段（msg_type=127）—— 可能还没解锁火车",
                "trains": [], "stock": {}, "farm_id": "", "op_time": None,
                "now_ms": now, "sent": 1}

    stock = stock_map(next((m for m in messages
                            if _int(m.get("msg_type")) == MSG_WAREHOUSE_SNAP), None))
    train_rows = segment.get("train_list")
    trains = [shape_train(row, stock) for row in train_rows or []
              if isinstance(row, dict)]
    return {"status": "success", "code": code, "message": "",
            "trains": trains, "stock": stock,
            "farm_id": str(segment.get("farm_id") or ""),
            "op_time": _int(segment.get("op_time")) or now,
            "now_ms": now, "sent": 1}


def stock_map(segment: object) -> dict[int, int]:
    """`msg_type=3.warehouses[]` → `{item_id: count}`（同一物品跨类目求和）。"""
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


def shape_train(raw: dict, stock: dict[int, int] | None = None) -> dict:
    """一列车 → 归一化结构（车厢已展开、状态已转文字）。"""
    stock = stock if isinstance(stock, dict) else {}
    status_code = _int(raw.get("train_status")) or 0
    boxes = [shape_box(row, stock) for row in raw.get("box_list") or []
             if isinstance(row, dict)]
    boxes.sort(key=lambda box: box["slot"])
    return {
        "train_item_id": _int(raw.get("train_item_id")),
        "is_unlock": _int(raw.get("is_unlock")) or 0,
        "train_status": status_code,
        "status_text": TRAIN_STATUS.get(status_code, f"未知({status_code})"),
        "unlock_level": _int(raw.get("unlock_level")) or 0,
        "unlock_gold": _int(raw.get("unlock_gold")) or 0,
        "depart_time": _int(raw.get("depart_time")) or 0,
        "back_time": _int(raw.get("back_time")) or 0,
        "skin_item_id": _int(raw.get("skin_item_id")) or 0,
        "boxes": boxes,
        "ready_slots": [box["slot"] for box in boxes
                        if box["box_status"] == BOX_WAIT_COLLECT],
        "empty_slots": [box["slot"] for box in boxes
                        if box["box_status"] == BOX_EMPTY],
        "exp": sum(box["exp"] for box in boxes if box["box_status"] == BOX_WAIT_COLLECT),
        "coin": sum(box["coin"] for box in boxes if box["box_status"] == BOX_WAIT_COLLECT),
    }


def shape_box(raw: dict, stock: dict[int, int] | None = None) -> dict:
    """一节车厢 → 归一化结构（含库存与缺口）。"""
    stock = stock if isinstance(stock, dict) else {}
    item_id = _int(raw.get("item_id")) or 0
    count = _int(raw.get("count")) or 0
    status_code = _int(raw.get("box_status")) or 0
    have = int(stock.get(item_id, 0))
    return {
        "slot": _int(raw.get("slot")) or 0,
        "item_id": item_id,
        "item_name": item_name(item_id) if item_id else "—",
        "count": count,
        "box_status": status_code,
        "status_text": BOX_STATUS.get(status_code, f"未知({status_code})"),
        "stock": have,
        "short": max(0, count - have),
        "second_item_id": _int(raw.get("second_item_id")) or 0,
        "second_item_count": _int(raw.get("second_item_count")) or 0,
        "exp": _int(raw.get("exp")) or 0,
        "coin": _int(raw.get("coin")) or 0,
        "user_id": str(raw.get("user_id") or "0"),
        "farm_id": str(raw.get("farm_id") or "0"),
        "status": _int(raw.get("status")) or 0,
        "thank": _int(raw.get("thank")) or 0,
    }


def segment_from_document(document: object, *, now_ms: int | None = None) -> dict:
    """一份全景 → 火车判据段（`trains` / `stock` / `demand` / `farm_id` / `op_time`）。

    为什么需要它（2026-10-25 用户实测：火车页「车厢」和「车厢明细」对不上）：
    页面上一半区块读**当前快照 doc**（`train_list[].box_list` 拍平表），另一半读
    `checkin_state.json` 的 `farm_train` 段（只有自动通道跑一轮才写，间隔 10 分钟）。
    两份数据来自不同时刻，自然对不上 —— 数据本来就在同一份全景里，就该只有一份。

    找不到 `msg_type=127` 或 `train_list` 是空的，返回 `{}`：
    调用方应**保持原样**而不是拿空数据覆盖（没解锁火车 ≠ 火车没了）。
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    messages = _messages_of(document)
    segment = next((m for m in messages if _int(m.get("msg_type")) == MSG_TRAIN), None)
    if not isinstance(segment, dict):
        return {}
    rows = segment.get("train_list")
    if not isinstance(rows, list) or not rows:
        return {}
    stock = stock_map(next((m for m in messages
                            if _int(m.get("msg_type")) == MSG_WAREHOUSE_SNAP), None))
    trains = [shape_train(row, stock) for row in rows if isinstance(row, dict)]
    return {"trains": trains, "stock": stock, "demand": demand_of(trains, stock),
            "farm_id": str(segment.get("farm_id") or ""),
            "op_time": _int(segment.get("op_time")) or now}


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把「⟳ 获取最新数据」那份全景里的火车判据同步进 `farm_train` 段（**不发包**）。

    只更新**判据**，三条边界（都是踩过的坑）：

    * `checked_at` **保持原值**：它是「火车自动通道上一次跑」的时刻，
      `_probe_train` 用它算 10 分钟间隔。跟着同步一起刷新 → 通道永远到不了点 →
      自动火车再也不跑（这就是「更新不及时」的另一半原因）。
    * `collects` / `loads` 留着：那是**上一轮真做过的动作**，是历史，不是判据。
    * `skips` 清掉：它是「针对旧库存算出来的为什么没装」，新快照一来就过期，
      留着会让「现在」列写错原因（明明库存够了还写「缺 3」）。

    判据没变（trains + stock 指纹相同）就一个字都不写：事件采集一分钟好几次，
    没必要反复改文件。
    """
    fresh = segment_from_document(document)
    if not fresh:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_train")
    old = old if isinstance(old, dict) else {}
    stamp = now or _now()
    fingerprint = json.dumps([fresh["trains"], sorted(fresh["stock"].items())],
                             ensure_ascii=False, sort_keys=True)
    if old.get("fingerprint") == fingerprint:
        return old                       # 同一份数据：不动盘、也不动时间戳
    segment = dict(old)
    for key in ("trains", "stock", "demand", "farm_id", "op_time"):
        segment[key] = fresh[key]
    segment["fingerprint"] = fingerprint
    segment["data_at"] = stamp           # 这份判据是哪一刻的数据（快照时刻）
    segment["synced_at"] = stamp
    segment["data_source"] = "panorama"
    segment.pop("skips", None)           # 旧库存的结论，清掉（见上）
    segment.setdefault("checked_at", stamp)
    state["farm_train"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return segment


def trains_text(trains: list[dict]) -> str:
    """一行话概括：2 节待装 / 1 节可领 / 1 列未解锁。"""
    parts = []
    for train in trains:
        if not train.get("is_unlock"):
            parts.append(f"{train_label(train['train_item_id'])} 未解锁"
                         f"（Lv{train.get('unlock_level')}）")
            continue
        parts.append(f"{train_label(train['train_item_id'])} {train['status_text']}"
                     f"（待装 {len(train['empty_slots'])} / 可领 {len(train['ready_slots'])}）")
    return "｜".join(parts) if parts else "没有火车（可能还没解锁）"


# ============================================================================
# 二、名单与开关（纯本地）
# ============================================================================

def watch_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    return Path(WATCH_PATH_OVERRIDE) if WATCH_PATH_OVERRIDE else paths.TRAIN_WATCH_PATH


def normalize_watch(doc: object) -> dict:
    """把任意形状的名单文件归一化：坏字段丢掉、`item_id` 统一成 int、去重保序。"""
    watch = {"enabled": bool(WATCH_DEFAULTS["enabled"]),
             "auto_load": bool(WATCH_DEFAULTS["auto_load"]),
             "auto_produce": bool(WATCH_DEFAULTS["auto_produce"]),
             "max_loads": int(WATCH_DEFAULTS["max_loads"]),
             "items": []}
    if not isinstance(doc, dict):
        return watch
    for key in ("enabled", "auto_load", "auto_produce"):
        if key in doc:
            watch[key] = bool(doc.get(key))
    loads = _int(doc.get("max_loads"))
    if loads is not None:
        watch["max_loads"] = max(1, loads)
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
        watch["items"].append({"item_id": item_id,
                               "name": name or item_name(item_id)})
    return watch


def load_watch(path: Path | str | None = None) -> dict:
    """读名单文件；文件不存在 / 坏了 → 退回默认（**空名单 = 不限种类**）。"""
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


def allows(watch: dict, item_id: object) -> bool:
    """名单是否允许装这件东西 —— **空名单 = 允许全部**。"""
    entries = watch.get("items") or []
    if not entries:
        return True
    return _int(item_id) in {entry["item_id"] for entry in entries}


# ============================================================================
# 三、判定（纯函数，不发包）
# ============================================================================

def plan_collect(trains: list[dict], *, max_collects: int = 8) -> dict:
    """算这一轮领哪几列、每列领哪几节 → `{"collects": [...], "skips": [...]}`。

    `slots` 用客户端同款格式 `<train_item_id>:<slot>`，多节用逗号拼 ——
    **一列一条请求**（38053~38055 是手点三次，服务端一次也收得下多节）。
    """
    collects: list[dict] = []
    skips: list[dict] = []
    for train in trains:
        train_id = train.get("train_item_id")
        if not train.get("is_unlock"):
            skips.append({"train_item_id": train_id, "reason": "还没解锁"})
            continue
        slots = list(train.get("ready_slots") or [])
        if not slots:
            continue
        boxes = [box for box in train.get("boxes") or []
                 if box["slot"] in set(slots)]
        collects.append({
            "train_item_id": train_id,
            "slot_ids": slots,
            "slots": ",".join(f"{train_id}:{slot}" for slot in slots),
            "boxes": boxes,
            "exp": sum(box["exp"] for box in boxes),
            "coin": sum(box["coin"] for box in boxes),
            "item_text": " + ".join(f"{box['item_name']}×{box['count']}" for box in boxes),
        })
    return {"collects": collects[:max(0, int(max_collects))], "skips": skips}


def plan_load(trains: list[dict], stock: dict[int, int], watch: dict,
              *, max_loads: int = DEFAULT_MAX_LOADS) -> dict:
    """算这一轮装哪几节车厢 → `{"loads": [...], "skips": [...]}`。

    三道闸：

    1. 总开关 / `auto_load` 关着 → 一条不装；
    2. 只装 `train_status=0`（未装满）+ `box_status=0`（未装箱）的车厢；
    3. 库存够这一节的需求（`stock >= count`），且名单允许 —— 缺货在本地拦下，
       **绝不发注定回 20121 的请求**（更不会花彩虹币补）。

    库存按顺序逐个扣：两节车厢都要面包×6、仓里只有 10 个时，只装前一节。
    """
    loads: list[dict] = []
    skips: list[dict] = []
    left = {int(k): int(v) for k, v in (stock or {}).items()}
    if not watch.get("enabled"):
        return {"loads": [], "skips": [
            {"train_item_id": train.get("train_item_id"), "slot": box["slot"],
             "item_id": box["item_id"], "reason": "总开关关着"}
            for train in trains for box in train.get("boxes") or []]}
    if not watch.get("auto_load"):
        return {"loads": [], "skips": [
            {"train_item_id": train.get("train_item_id"), "slot": box["slot"],
             "item_id": box["item_id"], "reason": "自动装箱关着"}
            for train in trains for box in train.get("boxes") or []]}

    for train in trains:
        train_id = train.get("train_item_id")
        if not train.get("is_unlock"):
            skips.append({"train_item_id": train_id, "slot": None, "item_id": None,
                          "reason": f"未解锁（Lv{train.get('unlock_level')}）"})
            continue
        if train.get("train_status") != TRAIN_NO_FULL:
            continue                      # 已发车 / 等取货：装了也没用
        for box in train.get("boxes") or []:
            if box["box_status"] != BOX_EMPTY:
                continue
            base = {"train_item_id": train_id, "slot": box["slot"],
                    "item_id": box["item_id"], "name": box["item_name"],
                    "count": box["count"], "exp": box["exp"], "coin": box["coin"]}
            if not box["count"]:
                skips.append(dict(base, reason="这一节没有需求（空箱）"))
                continue
            if not allows(watch, box["item_id"]):
                skips.append(dict(base, reason="不在名单"))
                continue
            have = int(left.get(int(box["item_id"]), 0))
            if have < box["count"]:
                skips.append(dict(base, reason=f"库存 {have}/{box['count']}，缺 "
                                               f"{box['count'] - have}"))
                continue
            loads.append(dict(base, stock_before=have))
            left[int(box["item_id"])] = have - box["count"]
            if len(loads) >= max(0, int(max_loads)):
                break
        if len(loads) >= max(0, int(max_loads)):
            break
    return {"loads": loads, "skips": skips}


def demand_of(trains: list[dict], stock: dict[int, int]) -> dict[int, int]:
    """这一轮**待装车厢**还缺多少货 → `{item_id: 缺多少}`（纯函数，给排产用）。

    只算 `train_status=0` + `box_status=0` 的车厢：已经装好 / 在路上的不用再生产。
    同一件物品跨多节车厢时先求和再扣一次库存，避免两节车厢各扣一遍。
    """
    need: dict[int, int] = {}
    for train in trains:
        if not train.get("is_unlock") or train.get("train_status") != TRAIN_NO_FULL:
            continue
        for box in train.get("boxes") or []:
            if box["box_status"] != BOX_EMPTY or not box["count"]:
                continue
            item_id = int(box["item_id"])
            need[item_id] = need.get(item_id, 0) + int(box["count"])
    out: dict[int, int] = {}
    for item_id, want in need.items():
        gap = want - int((stock or {}).get(item_id, 0))
        if gap > 0:
            out[item_id] = gap
    return out


# ============================================================================
# 四、写：领奖 / 装箱
# ============================================================================

def collect_once(train_item_id: int | str, slots: list[int] | tuple[int, ...] | str,
                 token: str | None = None, *, fv: str | int | None = None,
                 ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                 use_proxy: bool = False) -> dict:
    """领一列车的奖励。`slots` 可以是 `[1, 2]` 或已经拼好的 `"700201:2,700201:3"`。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    train_id = str(train_item_id)
    if isinstance(slots, str):
        slots_text = slots
        slot_ids = [int(part.split(":")[-1]) for part in slots.split(",") if part.strip()]
    else:
        slot_ids = [int(slot) for slot in slots]
        slots_text = ",".join(f"{train_id}:{slot}" for slot in slot_ids)
    params = {"train_item_id": train_id, "slots": slots_text}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_COLLECT, params,
                                                             token, fv, ts)
    try:
        status, text = _send(PATH_COLLECT, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "train_item_id": _int(train_item_id), "slot_ids": slot_ids,
                "slots": slots_text, "trains": [], "items": [], "sent": 1,
                "ts": used_ts, "body": body, "signing": ""}
    result = parse_collect(status, text)
    result.update({"train_item_id": _int(train_item_id), "slot_ids": slot_ids,
                   "slots": slots_text, "sent": 1, "ts": used_ts, "body": body,
                   "signing": lover_api.signing_payload(PATH_COLLECT, body_params)})
    return result


def parse_collect(status: int, text: str) -> dict:
    """领取响应 → `{"status","code","message","trains","items","gold_inc","exp_inc"}`。

    * `trains` ← `msg_type=127.train_list`（**领取后的整份新状态**）；
    * `items` ← `msg_type=102.warehouses[].items_inc`（领到仓库的东西）；
    * `gold_inc` / `exp_inc` ← `msg_type=103`（**不一定有** —— 38053/38054/38055
      三条都只回 127 + 102，金币/经验是箱子自带的 `coin`/`exp`，所以这里允许缺省，
      页面用箱子上的数合计，不假装服务端回了增量）。
    """
    return _parse_write(status, text, msg_type=MSG_TRAIN, ok_note="领取成功")


def load_once(train_item_id: int | str, slot: int | str, farm_id: str,
              token: str | None = None, *, fv: str | int | None = None,
              ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False) -> dict:
    """装一节车厢（`train/containerize`）。`rainbow_coin` 恒为 0。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"containerized_farm_id": str(farm_id),
              "slot": str(slot),
              "rainbow_coin": "0",
              "train_item_id": str(train_item_id)}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_LOAD, params,
                                                             token, fv, ts)
    try:
        status, text = _send(PATH_LOAD, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "train_item_id": _int(train_item_id), "slot": _int(slot),
                "trains": [], "items": [], "sent": 1, "ts": used_ts, "body": body,
                "signing": ""}
    result = parse_load(status, text)
    result.update({"train_item_id": _int(train_item_id), "slot": _int(slot),
                   "sent": 1, "ts": used_ts, "body": body,
                   "signing": lover_api.signing_payload(PATH_LOAD, body_params)})
    return result


def parse_load(status: int, text: str) -> dict:
    """装箱响应 → 同款结构；`20121 物品不足` 在这里翻成人话。"""
    return _parse_write(status, text, msg_type=MSG_TRAIN, ok_note="装箱成功")


def preview_load(train_item_id: object, slot: object, farm_id: object,
                 token: str | None = None, *, fv: str | int | None = None,
                 ts: int | None = None) -> dict:
    """造一条「装这一节车厢」的展示条目（**不发包**，签名真算）。

    参数顺序必须与 `load_once` 一模一样 —— 游戏的 body 是 key 顺序拼接的，
    顺序变了 sig 就对不上（这里只是预览，但「预览的 body 与真发的不一致」更坏）。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"containerized_farm_id": str(farm_id), "slot": str(slot),
              "rainbow_coin": "0", "train_item_id": str(train_item_id)}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_LOAD, params, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"装箱 列车 {train_item_id} 车厢 {slot}  ts={used_ts}", "ts": used_ts,
            "body": body,
            "request_text": lover_api.build_request_text(
                PATH_LOAD, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_LOAD, body_params).replace(token, masked)}


def preview_collect(train_item_id: object, slot: object,
                    token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「领这一节车厢奖励」的展示条目（**不发包**，签名真算）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    slots_text = f"{train_item_id}:{slot}"
    params = {"train_item_id": str(train_item_id), "slots": slots_text}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_COLLECT, params, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"领奖 列车 {train_item_id} 车厢 {slot}（slots={slots_text}）"
                     f"  ts={used_ts}", "ts": used_ts,
            "body": body,
            "request_text": lover_api.build_request_text(
                PATH_COLLECT, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_COLLECT, body_params).replace(token, masked)}


def _parse_write(status: int, text: str, *, msg_type: int, ok_note: str) -> dict:
    """领奖 / 装箱共用的响应解析（两者回执都是 `127` + `102`，结构一致）。"""
    empty = {"trains": [], "items": [], "gold_inc": None, "exp_inc": None,
             "op_time": None, "stock": {}}
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return dict(empty, status="error", code=None,
                    message=f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}")
    if not isinstance(document, dict):
        return dict(empty, status="error", code=None,
                    message=f"响应不是对象（HTTP {status}）：{str(text)[:120]}")

    code = _int(document.get("result"))
    detail = str(document.get("error_msg") or "").strip()
    if code is not None and code != RESULT_OK:
        note = _message_of(code)
        message = f"服务端返回 {code}" + (f" {detail}" if detail else "")
        if note:
            message += f"（{note}）"
        return dict(empty, status="error", code=code, message=message)

    messages = _messages_of(document)
    segment = next((m for m in messages if _int(m.get("msg_type")) == msg_type), None)
    trains = []
    if isinstance(segment, dict):
        trains = [shape_train(row) for row in segment.get("train_list") or []
                  if isinstance(row, dict)]
    items: list[dict] = []
    for message in messages:
        if _int(message.get("msg_type")) != MSG_WAREHOUSE:
            continue
        for warehouse in message.get("warehouses") or []:
            if not isinstance(warehouse, dict):
                continue
            for item in (warehouse.get("items_inc") or []) + (warehouse.get("items_cost") or []):
                if not isinstance(item, dict):
                    continue
                items.append({"item_id": _int(item.get("item_id")),
                              "count": _int(item.get("count")) or 0,
                              "category": _int(warehouse.get("category"))})
    basic = next((m for m in messages if _int(m.get("msg_type")) == MSG_BASIC_INFO), None)
    got_text = "、".join(f"{item_name(item['item_id'])}×{item['count']}" for item in items)
    return dict(empty, status="success", code=code,
                message=ok_note + (f"｜{got_text}" if items else ""),
                trains=trains, items=items,
                gold_inc=(_int(basic.get("gold_inc")) if isinstance(basic, dict) else None),
                exp_inc=(_int(basic.get("exp_inc")) if isinstance(basic, dict) else None),
                op_time=(_int(segment.get("op_time")) if isinstance(segment, dict) else None))


# ============================================================================
# 五、一轮自动化：领奖 → 装箱 → 缺货排产
# ============================================================================

def auto_run(token: str | None = None, *, fv: str | int | None = None,
             watch: dict | None = None, store=None,
             max_loads: int | None = None, max_tasks: int = DEFAULT_MAX_TASKS,
             timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
             sleep: float = DEFAULT_SLEEP, path: Path | str | None = None,
             now_ms: int | None = None) -> dict:
    """跑一轮火车：拉全景 → 领可领的奖 → 装能装的车厢 → 车厢缺货排产。

    * 总开关关着 → **一条写请求都不发**（状态照样刷新落盘）；
    * 领过奖的列车本轮**不再装箱**（服务端已换新需求，旧快照装错）；
    * 装箱只在库存够的时候发（缺货本地拦下，不发注定 20121 的请求）；
    * 生产走 `store_policy.plan_production(demand_cap="demand")`：
      车厢一次要多少就排多少，**临时无视物品上限**。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    watch = watch if isinstance(watch, dict) else load_watch()
    limit = int(watch.get("max_loads") or DEFAULT_MAX_LOADS) if max_loads is None \
        else int(max_loads)

    snap = fetch_panorama(token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                          now_ms=now_ms)
    if snap.get("status") != "success":
        return {"status": "error", "trains": [], "collects": [], "loads": [], "skips": [],
                "production": {"tasks": [], "notes": []}, "sent": 1,
                "message": str(snap.get("message") or "拉全景失败"),
                "saved": save({"status": "error", "trains": [], "collects": [],
                               "loads": [], "skips": [], "sent": 1,
                               "message": str(snap.get("message") or "拉全景失败")},
                              path=path)}

    trains = list(snap.get("trains") or [])
    stock = dict(snap.get("stock") or {})
    farm_id = str(snap.get("farm_id") or "")
    sent = 1                                   # 已发：panorama

    decision = plan_collect(trains)
    collects = decision["collects"] if watch.get("enabled") else []
    dead = {entry["train_item_id"] for entry in collects}   # 领过奖 → 本轮不装它的箱

    done: list[dict] = []
    errors: list[str] = []
    for entry in collects:
        one = collect_once(entry["train_item_id"], entry["slots"], token,
                           fv=fv, timeout=timeout, use_proxy=use_proxy)
        sent += 1
        if one.get("status") != "success":
            errors.append(str(one.get("message") or "领取失败"))
            continue
        done.append({"train_item_id": entry["train_item_id"],
                     "slot_ids": entry["slot_ids"], "slots": entry["slots"],
                     "exp": entry["exp"], "coin": entry["coin"],
                     "item_text": entry["item_text"], "items": one.get("items") or [],
                     "at": _now(), "message": one.get("message")})
        for item in one.get("items") or []:
            item_id = _int(item.get("item_id"))
            if item_id is not None:
                stock[item_id] = stock.get(item_id, 0) + int(item.get("count") or 0)
        # 领完奖，服务端**立刻把这几节车厢换成新需求**（回执 msg_type=127 就是那份新状态）。
        # 不把它合进来，落盘的 trains 还写着「可领奖」→ 页面显示滞后 10 分钟，
        # 探针也会以为还有奖可领（2026-10-25 用户反馈「车厢信息更新不及时」）。
        # 回执里没有仓库快照，所以库存仍用本轮全景那份，只覆盖箱状态与需求。
        for fresh_train in one.get("trains") or []:
            if fresh_train.get("train_item_id") != entry["train_item_id"]:
                continue
            for train in trains:
                if train.get("train_item_id") != entry["train_item_id"]:
                    continue
                boxes = []
                for box in fresh_train.get("boxes") or []:
                    box = dict(box)
                    box["stock"] = int(stock.get(box["item_id"], 0))
                    box["short"] = max(0, int(box["count"]) - box["stock"])
                    boxes.append(box)
                train["boxes"] = boxes
                train["ready_slots"] = [box["slot"] for box in boxes
                                        if box["box_status"] == BOX_WAIT_COLLECT]
                train["empty_slots"] = [box["slot"] for box in boxes
                                        if box["box_status"] == BOX_EMPTY]
                train["exp"] = sum(box["exp"] for box in boxes
                                   if box["box_status"] == BOX_WAIT_COLLECT)
                train["coin"] = sum(box["coin"] for box in boxes
                                    if box["box_status"] == BOX_WAIT_COLLECT)
        if sleep:
            time.sleep(sleep)

    # ---- 装箱（跳过本轮领过奖的列车：服务端已经把它的需求换了一单）----
    fresh = [train for train in trains if train.get("train_item_id") not in dead]
    load_plan = plan_load(fresh, stock, watch, max_loads=limit)
    loads: list[dict] = []
    for entry in load_plan["loads"]:
        one = load_once(entry["train_item_id"], entry["slot"], farm_id, token,
                        fv=fv, timeout=timeout, use_proxy=use_proxy)
        sent += 1
        if one.get("status") != "success":
            errors.append(str(one.get("message") or "装箱失败"))
            continue
        loads.append({"train_item_id": entry["train_item_id"], "slot": entry["slot"],
                      "item_id": entry["item_id"], "name": entry["name"],
                      "count": entry["count"], "exp": entry["exp"], "coin": entry["coin"],
                      "at": _now(), "message": one.get("message")})
        stock[int(entry["item_id"])] = max(
            0, int(stock.get(int(entry["item_id"]), 0)) - int(entry["count"]))
        # 本地把这一节推进到「已装箱」：下面的缺口只算**还没装上的**，
        # 否则刚装完的 20 个大豆又会算成「车厢还缺 20」（自检抓到的）。
        for train in trains:
            if train.get("train_item_id") != entry["train_item_id"]:
                continue
            for box in train.get("boxes") or []:
                if box["slot"] == entry["slot"]:
                    box["box_status"] = BOX_LOADED
                    box["status_text"] = BOX_STATUS[BOX_LOADED]
            train["empty_slots"] = [box["slot"] for box in train["boxes"]
                                    if box["box_status"] == BOX_EMPTY]
        if sleep:
            time.sleep(sleep)

    # ---- 生产：按「装完之后仍缺」的缺口排（车厢需求 = 临时上限）----
    production = {"tasks": [], "notes": [], "sent": 0}
    remaining = [train for train in fresh]
    gaps = demand_of(remaining, stock)
    if gaps and watch.get("enabled") and watch.get("auto_produce"):
        production = _produce(gaps, store=store, token=token, fv=fv,
                              timeout=timeout, use_proxy=use_proxy,
                              max_tasks=max_tasks, sleep=sleep)

    status, message = _summary(watch, trains, collects, done, loads,
                              load_plan["skips"], production, errors)
    result = {
        "status": status, "message": message,
        "trains": trains, "stock": stock, "farm_id": farm_id,
        "collects": done, "loads": loads, "skips": load_plan["skips"],
        "demand": gaps, "production": production,
        "op_time": snap.get("op_time"), "sent": sent + int(production.get("sent") or 0),
        "watch": {"enabled": bool(watch.get("enabled")),
                  "auto_load": bool(watch.get("auto_load")),
                  "auto_produce": bool(watch.get("auto_produce")),
                  "max_loads": int(watch.get("max_loads") or DEFAULT_MAX_LOADS),
                  "items": [entry["item_id"] for entry in watch.get("items") or []]},
    }
    result["saved"] = save(result, path=path)
    return result


def _produce(gaps: dict[int, int], *, store, token, fv, timeout, use_proxy,
             max_tasks: int, sleep: float) -> dict:
    """按车厢缺口排产 / 补种。没有数据库就只说明、不发包。"""
    if store is None:
        return {"tasks": [], "sent": 0,
                "notes": ["没有可用数据库 —— 这一轮只装箱，不排产"]}
    try:
        import store_policy as sp
    except Exception as error:                     # noqa: BLE001
        return {"tasks": [], "sent": 0, "notes": [f"排产模块不可用：{error}"]}

    tasks, notes = sp.plan_production(store, demand=gaps, max_tasks=max_tasks,
                                      demand_cap=sp.DEMAND_CAP_DEMAND)
    rows = [{"kind": task.kind, "item_id": task.item_id,
             "name": sp.name_of(task.item_id), "runs": task.runs,
             "factory_id": task.factory_id, "field_ids": list(task.field_ids),
             "text": task.describe()} for task in tasks]
    if not tasks:
        return {"tasks": [], "notes": list(notes), "sent": 0}
    report = sp.run_tasks(store, tasks, send=True, token=token, fv=fv,
                          timeout=timeout, use_proxy=use_proxy, delay=sp.DEFAULT_DELAY)
    notes = list(notes) + list(report.lines())
    return {"tasks": rows, "notes": notes, "sent": int(report.sent or 0),
            "errors": list(report.errors)}


def _summary(watch, trains, collects, done, loads, skips, production, errors) -> tuple[str, str]:
    """把这一轮的结果压成一句人话（页面 / CLI 都用它）。"""
    if not watch.get("enabled"):
        return "skipped", "自动火车关着：只刷新了状态，一条写请求都没发"
    parts: list[str] = []
    if done:
        coin = sum(one.get("coin") or 0 for one in done)
        exp = sum(one.get("exp") or 0 for one in done)
        parts.append(f"领了 {sum(len(one['slot_ids']) for one in done)} 节车厢"
                     f"（约 +{coin} 金币 +{exp} 经验）")
    if loads:
        parts.append(f"装了 {len(loads)} 节：" + "、".join(
            f"{one['name']}×{one['count']}" for one in loads))
    if production.get("tasks"):
        parts.append(f"排产 {len(production['tasks'])} 个任务")
    if errors:
        parts.append("失败：" + "；".join(errors[:2]))
    if parts:
        status = "partial" if errors else "success"
        return status, "；".join(parts)

    # 没事可做：把「为什么不动」说清楚，别只写一句「没有要做的」
    ready = sum(len(train.get("ready_slots") or []) for train in trains)
    empty = sum(len(train.get("empty_slots") or []) for train in trains)
    if not trains:
        return "skipped", "这份全景里没有火车段（可能还没解锁火车）"
    if ready:
        return "skipped", f"{ready} 节车厢可以领奖，但自动火车关着"
    if empty:
        short = [one for one in skips if "缺" in str(one.get("reason") or "")]
        if short:
            detail = "、".join(f"{one['name']} 缺 {one['reason'].split('缺')[-1].strip()}"
                               for one in short[:3])
            return "skipped", f"{empty} 节待装，但货不够：{detail}（已交给排产）"
        return "skipped", f"{empty} 节待装，但车厢要的东西不在名单里"
    return "skipped", "火车上没有可领 / 可装的车厢（都在路上或已装满）"


# ============================================================================
# 六、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_train")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_train` 段（读-改-写，原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment.pop("saved", None)
    segment["checked_at"] = _now()
    state["farm_train"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（操作行 / CLI）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过火车（点一次「查火车」即可）"
    trains = segment.get("trains") or []
    ready = sum(len(train.get("ready_slots") or []) for train in trains)
    empty = sum(len(train.get("empty_slots") or []) for train in trains)
    bits = [f"{len(trains)} 列车", f"{empty} 节待装", f"{ready} 节可领"]
    if segment.get("collects"):
        bits.append(f"上次领 {len(segment['collects'])} 列")
    if segment.get("loads"):
        bits.append(f"装 {len(segment['loads'])} 节")
    return "｜".join(bits)


def rows(trains: list[dict] | None = None, segment: dict | None = None) -> list[dict]:
    """页面用：一节车厢一行。`trains` 给了就用实时的，否则退回落盘。"""
    segment = segment if isinstance(segment, dict) else state_of()
    trains = trains if trains is not None else (segment.get("trains") or [])
    collected = {(one.get("train_item_id"), slot)
                 for one in segment.get("collects") or []
                 for slot in one.get("slot_ids") or []}
    loaded = {(one.get("train_item_id"), one.get("slot"))
              for one in segment.get("loads") or []}
    skipped = {(one.get("train_item_id"), one.get("slot")): one.get("reason")
               for one in segment.get("skips") or []}
    out: list[dict] = []
    for train in trains:
        train_id = train.get("train_item_id")
        if not train.get("is_unlock"):
            out.append({"train": train_label(train_id), "train_id": train_id,
                        "train_status": "未解锁", "slot": None, "item": "—",
                        "count": None, "stock": None, "box_status": "—",
                        "exp": None, "coin": None,
                        "note": f"Lv{train.get('unlock_level')} / "
                                f"{train.get('unlock_gold')} 金币解锁"})
            continue
        for box in train.get("boxes") or []:
            key = (train_id, box["slot"])
            if key in collected:
                note = "这轮领了"
            elif key in loaded:
                note = "这轮装了"
            elif box["box_status"] == BOX_WAIT_COLLECT:
                note = "可领奖"
            elif box["box_status"] == BOX_LOADED:
                note = "已装箱"
            elif key in skipped:
                note = str(skipped[key])
            elif box["short"]:
                note = f"缺 {box['short']}"
            else:
                note = "可以装"
            out.append({"train": train_label(train_id), "train_id": train_id,
                        "train_status": train.get("status_text"),
                        "slot": box["slot"], "item": box["item_name"],
                        "count": box["count"], "stock": box["stock"],
                        "box_status": box["status_text"],
                        "exp": box["exp"], "coin": box["coin"], "note": note})
    return out


def watch_rows(watch: dict | None = None) -> list[dict]:
    """页面用：名单一行。"""
    watch = watch if isinstance(watch, dict) else load_watch()
    return [{"item_id": entry["item_id"],
             "name": entry.get("name") or item_name(entry["item_id"])}
            for entry in watch.get("items") or []]


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 panorama」展示条目（**不发包**，签名真算）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                        token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"全景（只读，读 msg_type=127 火车 + msg_type=3 库存）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(
                PATH_PANORAMA, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_PANORAMA, params).replace(token, masked)}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ============================================================================
# 七、自检（不发真包、不碰真账号文件）
# ============================================================================

def selftest() -> int:
    import tempfile

    passed = failed = 0

    def check(name: str, condition: object, detail: str = "") -> None:
        nonlocal passed, failed
        if condition:
            passed += 1
            print(f"  ✓ {name}")
        else:
            failed += 1
            print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))

    print("== 火车：签名回归（38053 / 38054 / 38055）==")
    token = "<ACCESS_TOKEN>"
    from lover_sig import calculate_sig
    for sample in CAPTURES_COLLECT:
        params = dict(sample["params"])
        params.update({"access_token": token, "fv": 3091, "ts": sample["ts"]})
        got = calculate_sig("POST", PATH_COLLECT, params)
        check(f"{sample['note']} 的 sig 1:1 复现", got == sample["sig"],
              f"算出 {got}，抓包 {sample['sig']}")

    print("== 火车：解析全景（当前账号一次真实快照）==")
    # 全景一次带回两段：127 火车 + 3 库存（真实 panorama 就是这样）
    merged = {"result": 1,
              "messages": FIXTURE_SNAPSHOT["messages"] + FIXTURE_STOCK["messages"]}
    snap = parse_snapshot(200, json.dumps(merged, ensure_ascii=False))
    check("解析成功", snap["status"] == "success", snap.get("message"))
    check("三列车都读出来了", len(snap["trains"]) == 3,
          str([t["train_item_id"] for t in snap["trains"]]))
    check("farm_id 取的是 127 段里的（装箱要用）",
          snap["farm_id"] == "985100000000001", snap["farm_id"])
    check("库存快照：面包 1 / 薰衣草 3 / 大豆 6",
          (snap["stock"].get(204001), snap["stock"].get(201006),
           snap["stock"].get(201003)) == (1, 3, 6), str(snap["stock"]))

    first = snap["trains"][0]
    check("700201 状态 0 = 未装满", first["train_status"] == TRAIN_NO_FULL
          and first["status_text"] == "未装满", first["status_text"])
    check("700201 三节全未装箱",
          [b["box_status"] for b in first["boxes"]] == [0, 0, 0],
          str([b["box_status"] for b in first["boxes"]]))
    check("700201 三节都算「待装」", first["empty_slots"] == [1, 2, 3],
          str(first["empty_slots"]))
    check("没有可领的箱（状态 2）", first["ready_slots"] == [], str(first["ready_slots"]))
    check("车厢缺口按库存算：面包 6 − 1 = 5", first["boxes"][0]["short"] == 5,
          str(first["boxes"][0]))
    check("第三节薰衣草：6 − 3 = 缺 3", first["boxes"][2]["short"] == 3,
          str(first["boxes"][2]))
    check("700203 未解锁（Lv25 / 14000 金币）",
          snap["trains"][2]["is_unlock"] == 0
          and snap["trains"][2]["unlock_level"] == 25
          and snap["trains"][2]["unlock_gold"] == 14000,
          str(snap["trains"][2]))

    print("== 火车：解析领奖回执（38053）==")
    after = parse_collect(200, json.dumps(FIXTURE_COLLECT, ensure_ascii=False))
    check("领取成功", after["status"] == "success", after.get("message"))
    first_after = after["trains"][0]
    check("回执里 700201 变成「等待取货」（2）",
          first_after["train_status"] == TRAIN_WAIT_COLLECT
          and first_after["status_text"] == "等待取货", first_after["status_text"])
    check("可领的是 slot2 / slot3", first_after["ready_slots"] == [2, 3],
          str(first_after["ready_slots"]))
    check("slot1 领完变成未装箱（0）", first_after["boxes"][0]["box_status"] == 0,
          str(first_after["boxes"][0]))
    check("可领奖励合计 27+27 金币 / 45+45 经验",
          (first_after["coin"], first_after["exp"]) == (54, 90),
          f"{first_after['coin']} / {first_after['exp']}")
    check("入库明细读出 901007 / 905003",
          sorted(item["item_id"] for item in after["items"]) == [901007, 905003],
          str(after["items"]))
    check("没有 103 段时不假装有金币增量（38053 就没回）",
          after["gold_inc"] is None and after["exp_inc"] is None,
          f"{after['gold_inc']} / {after['exp_inc']}")

    print("== 火车：失败响应 ==")
    check("非 JSON → error 且带 HTTP 码",
          parse_collect(500, "<html>").get("status") == "error")
    bad = parse_snapshot(200, json.dumps({"result": 170, "messages": []}))
    check("result=170 → error 且说 token 失效",
          bad["status"] == "error" and "token" in str(bad["message"]),
          str(bad.get("message")))
    empty = parse_snapshot(200, json.dumps({"result": 1, "messages": []}))
    check("没有 127 段不算失败，但要说清",
          empty["status"] == "success" and "没有火车段" in empty["message"],
          str(empty.get("message")))

    print("== 火车：领奖计划 ==")
    plan = plan_collect(snap["trains"])
    check("当前快照没有可领的（全 0）", plan["collects"] == [], str(plan["collects"]))
    plan = plan_collect(after["trains"])
    check("一次领一列的多节：slots=700201:2,700201:3",
          len(plan["collects"]) == 1
          and plan["collects"][0]["slots"] == "700201:2,700201:3",
          str(plan["collects"]))
    check("slot_ids = [2, 3]", plan["collects"][0]["slot_ids"] == [2, 3],
          str(plan["collects"][0]["slot_ids"]))
    check("奖励按节合计（54 金币 / 90 经验）",
          (plan["collects"][0]["coin"], plan["collects"][0]["exp"]) == (54, 90),
          str(plan["collects"][0]))
    check("未解锁的列车进 skips（不静默丢）",
          any(entry["train_item_id"] == 700203
              for entry in plan_collect(snap["trains"])["skips"]),
          str(plan_collect(snap["trains"])["skips"]))

    print("== 火车：装箱计划 ==")
    watch = normalize_watch({})
    check("默认开关：enabled / auto_load / auto_produce 全开",
          watch["enabled"] and watch["auto_load"] and watch["auto_produce"],
          str(watch))
    check("默认名单为空 = 不限种类", watch["items"] == [], str(watch["items"]))
    short = plan_load(snap["trains"], snap["stock"], watch)
    check("货不够 → 一条装箱都不发", short["loads"] == [], str(short["loads"]))
    check("缺货原因写清「库存 1/6，缺 5」",
          any("缺 5" in str(entry.get("reason")) for entry in short["skips"]),
          str(short["skips"]))

    # 面包 700201×2 + 700202×1 = 18，正好够；薰衣草 6、大豆 20
    rich = {204001: 18, 201006: 6, 201003: 20}
    plenty = plan_load(snap["trains"], rich, watch)
    check("库存够 → 6 节全装（700201 三节 + 700202 三节）", len(plenty["loads"]) == 6,
          str([(one["train_item_id"], one["slot"]) for one in plenty["loads"]]))
    check("未解锁的 700203 不装",
          all(one["train_item_id"] != 700203 for one in plenty["loads"]),
          str(plenty["loads"]))

    share = plan_load(snap["trains"], {204001: 6, 201006: 6, 201003: 20}, watch)
    check("库存按顺序扣：面包只有 6 → 700201 只装第一节，第二节进 skips",
          [(one["train_item_id"], one["slot"]) for one in share["loads"]
           if one["item_id"] == 204001] == [(700201, 1)],
          str([(one["train_item_id"], one["slot"], one["item_id"])
               for one in share["loads"]]))
    check("第二节面包缺货进 skips",
          any(one.get("train_item_id") == 700201 and one.get("slot") == 2
              and "缺 6" in str(one.get("reason")) for one in share["skips"]),
          str(share["skips"]))

    only_bread = normalize_watch({"items": [{"item_id": 204001}]})
    filtered = plan_load(snap["trains"], rich, only_bread)
    check("名单非空 = 只装名单里的（薰衣草被跳过）",
          all(one["item_id"] == 204001 for one in filtered["loads"])
          and any("不在名单" in str(one.get("reason")) for one in filtered["skips"]),
          str(filtered))

    check("auto_load 关着 → 一条不装",
          plan_load(snap["trains"], rich, normalize_watch({"auto_load": False}))["loads"] == [])
    check("总开关关着 → 一条不装",
          plan_load(snap["trains"], rich, normalize_watch({"enabled": False}))["loads"] == [])
    check("max_loads=1 → 只装最早的一节",
          len(plan_load(snap["trains"], rich, watch, max_loads=1)["loads"]) == 1)

    sent_train = json.loads(json.dumps(snap["trains"]))
    sent_train[0]["train_status"] = TRAIN_SEND
    check("已发车（1）的列车不装",
          all(one["train_item_id"] != 700201
              for one in plan_load(sent_train, rich, watch)["loads"]),
          str(plan_load(sent_train, rich, watch)["loads"]))
    loaded_train = json.loads(json.dumps(snap["trains"]))
    loaded_train[0]["boxes"][0]["box_status"] = BOX_LOADED
    check("已装箱（1）的车厢不再装",
          all(not (one["train_item_id"] == 700201 and one["slot"] == 1)
              for one in plan_load(loaded_train, rich, watch)["loads"]),
          str(plan_load(loaded_train, rich, watch)["loads"]))

    print("== 火车：车厢缺口（喂给排产）==")
    gaps = demand_of(snap["trains"], snap["stock"])
    check("缺口按物品汇总：面包 18−1=17 / 薰衣草 6−3=3 / 大豆 20−6=14",
          gaps == {204001: 17, 201006: 3, 201003: 14}, str(gaps))
    sent_gaps = demand_of(sent_train, {})
    check("已发车的列车不算缺口（700201 已发车）",
          all(item_id not in sent_gaps for item_id in (201006,)),
          str(sent_gaps))
    check("库存够就没缺口", demand_of(snap["trains"], rich) == {},
          str(demand_of(snap["trains"], rich)))

    print("== 火车：装箱请求（TRANSPORT 假发包）==")
    calls: list[tuple[str, str]] = []

    # 一轮自动化用这份「全景」：700201 有两节可领 + 仓里货够装 700202 三节
    auto_train = json.loads(json.dumps(FIXTURE_COLLECT["messages"][0]))
    auto_train["train_list"] += FIXTURE_SNAPSHOT["messages"][0]["train_list"][1:]
    auto_stock = {"msg_type": MSG_WAREHOUSE_SNAP, "op_time": 1792421100000,
                  "warehouses": [
                      {"category": 1, "items": [{"item_id": 201003, "count": 20},
                                                {"item_id": 201006, "count": 6}]},
                      {"category": 2, "items": [{"item_id": 204001, "count": 18}]}]}
    auto_pano = {"result": 1, "messages": [auto_train, auto_stock]}

    def fake(endpoint, body, *, timeout, use_proxy):
        calls.append((endpoint, body))
        if endpoint in (PATH_LOAD, PATH_COLLECT):
            return 200, json.dumps(FIXTURE_COLLECT, ensure_ascii=False)
        return 200, json.dumps(auto_pano, ensure_ascii=False)

    global TRANSPORT
    original = TRANSPORT
    TRANSPORT = fake
    try:
        calls.clear()
        one = load_once(700201, 1, "985100000000001", token, fv=3091)
        text = calls[0][1]
        check("装车 body 四个业务参数齐全",
              all(part in text for part in ("containerized_farm_id=985100000000001",
                                            "slot=1", "rainbow_coin=0",
                                            "train_item_id=700201")), text)
        check("rainbow_coin 恒为 0（绝不花彩虹币补货）", "rainbow_coin=0" in text, text)
        check("装车成功解析出 trains", one["status"] == "success"
              and len(one["trains"]) == 1, one.get("message"))
        check("装车响应也带签名说明（页面能展示）",
              "train/containerize" in str(one.get("signing")), str(one.get("signing")))

        calls.clear()
        load_fail = parse_load(200, json.dumps(FIXTURE_LOAD_SHORT, ensure_ascii=False))
        check("20121 翻成「物品不足」且给出下一步",
              load_fail["status"] == "error" and load_fail["code"] == 20121
              and "物品不足" in load_fail["message"] and "排产" in load_fail["message"],
              str(load_fail.get("message")))

        calls.clear()
        got = collect_once(700201, [2, 3], token, fv=3091)
        text = calls[0][1]
        check("领奖 body：slots=700201:2,700201:3（多节一次传）",
              "slots=700201:2,700201:3" in text, text)

        calls.clear()
        got = collect_once(700201, "700201:1,700201:2", token, fv=3091)
        check("已拼好的 slots 字符串原样发出", "slots=700201:1,700201:2" in calls[0][1],
              calls[0][1])
        check("slot_ids 从字符串里解出 [1, 2]", got["slot_ids"] == [1, 2],
              str(got["slot_ids"]))
    finally:
        TRANSPORT = original

    print("== 火车：一轮自动化（全 mock）==")
    calls.clear()
    TRANSPORT = fake
    try:
        with tempfile.TemporaryDirectory() as folder:
            state_file = Path(folder) / "checkin_state.json"
            watch_file = Path(folder) / "train_watch.json"
            global WATCH_PATH_OVERRIDE
            original_watch = WATCH_PATH_OVERRIDE
            WATCH_PATH_OVERRIDE = watch_file
            try:
                result = auto_run(token, fv=3091, store=None, watch=normalize_watch({}),
                                  sleep=0, path=state_file)
            finally:
                WATCH_PATH_OVERRIDE = original_watch

            check("先发 1 条 panorama（只读）", calls[0][0] == PATH_PANORAMA, str(calls[0][0]))
            check("本轮领了 1 列（700201 的 slot2/3）",
                  len(result["collects"]) == 1
                  and result["collects"][0]["slot_ids"] == [2, 3],
                  str(result["collects"]))
            check("领过奖的 700201 本轮不再装箱",
                  all(one["train_item_id"] != 700201 for one in result["loads"]),
                  str(result["loads"]))
            check("装了 700202 的三节（库存够）", len(result["loads"]) == 3,
                  str([(one["train_item_id"], one["slot"]) for one in result["loads"]]))
            check("这一轮没有剩余缺口（三节都装上了）",
                  result["production"]["tasks"] == [] and result["demand"] == {},
                  str(result["demand"]))
            check("一轮的 sent = 1 全景 + 1 领取 + 3 装箱 = 5", result["sent"] == 5,
                  str(result["sent"]))
            check("状态是 success（有动作、无失败）", result["status"] == "success",
                  result["status"])
            check("摘要写清领了几节 / 装了几节",
                  "领了 2 节" in result["message"] and "装了 3 节" in result["message"],
                  result["message"])
            check("落盘里有 farm_train 段", "farm_train" in checkin_mod.load_state(state_file),
                  str(list(checkin_mod.load_state(state_file))))

            # 总开关关掉 → 一条写请求都不发（只读 panorama 照发）
            calls.clear()
            off = auto_run(token, fv=3091, store=None,
                           watch=normalize_watch({"enabled": False}),
                           sleep=0, path=state_file)
            check("总开关关着：只发 1 条只读全景",
                  [one[0] for one in calls] == [PATH_PANORAMA],
                  str([one[0] for one in calls]))
            check("总开关关着：状态 skipped 且说明原因",
                  off["status"] == "skipped" and "关着" in off["message"],
                  off["message"])

            segment = state_of()          # 这里读的是真账号文件，只做「不崩」检查
            check("state_of() 对空 / 真文件都不炸", isinstance(segment, dict), str(segment))
    finally:
        TRANSPORT = original

    dry = _produce({204001: 5}, store=None, token=token, fv=3091, timeout=5.0,
                   use_proxy=False, max_tasks=3, sleep=0)
    check("没有数据库时只提示「不排产」，一条请求都不发",
          dry["tasks"] == [] and dry["sent"] == 0
          and any("数据库" in line for line in dry["notes"]), str(dry))

    print("== 火车：名单文件与展示 ==")
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "train_watch.json"
        WATCH_PATH_OVERRIDE = target
        try:
            check("文件不存在 → 默认（空名单 = 不限）", load_watch()["items"] == [])
            saved = save_watch({"enabled": True, "auto_load": False, "max_loads": 0,
                                "items": [{"item_id": 204001}, "201006", 204001]})
            check("写入时去重（204001 只留一次）",
                  [entry["item_id"] for entry in saved["items"]] == [204001, 201006],
                  str(saved["items"]))
            check("max_loads=0 被夹到 1", saved["max_loads"] == 1, str(saved["max_loads"]))
            back = load_watch()
            check("读回来一致（auto_load=False 保留）",
                  back["auto_load"] is False and len(back["items"]) == 2, str(back))
            check("文件真的写成 JSON", target.is_file())
        finally:
            WATCH_PATH_OVERRIDE = original_watch

    check("allows：空名单允许全部", allows(normalize_watch({}), 204001))
    check("allows：非空名单只放行名单里的",
          allows(normalize_watch({"items": [204001]}), 204001)
          and not allows(normalize_watch({"items": [204001]}), 201006))

    row_list = rows(snap["trains"], segment={})   # 显式空 segment：别读真账号的落盘
    check("页面行数 = 6 节车厢 + 1 行未解锁 = 7", len(row_list) == 7,
          str(len(row_list)))
    check("未解锁那行写明条件",
          any("Lv25" in str(one.get("note")) for one in row_list),
          str([one.get("note") for one in row_list]))
    check("缺货行写「缺 5」",
          any(one.get("note") == "缺 5" for one in row_list),
          str([one.get("note") for one in row_list]))

    segment = {"trains": snap["trains"], "collects": [{"train_item_id": 700201,
                                                       "slot_ids": [2, 3]}],
               "loads": [{"train_item_id": 700202, "slot": 1}], "skips": []}
    marked = rows(segment=segment)
    check("领过的车厢标「这轮领了」",
          any(one.get("note") == "这轮领了" for one in marked),
          str([one.get("note") for one in marked]))
    check("装过的车厢标「这轮装了」",
          any(one.get("note") == "这轮装了" for one in marked),
          str([one.get("note") for one in marked]))
    check("describe 一行给出三列车 / 待装 / 可领",
          "列车" in describe({"trains": snap["trains"]}), describe({"trains": snap["trains"]}))
    check("没查过时 describe 说明下一步",
          "还没查过火车" in describe({}), describe({}))

    print("== 火车：预演 ==")
    preview = preview_request(token, fv=3091)
    check("预演只发 1 条 panorama", PATH_PANORAMA in preview["request_text"],
          preview["request_text"][:80])
    check("预演里 token 已打码",
          token not in preview["request_text"] and "***" in preview["request_text"],
          preview["request_text"][:120])
    check("预演带签名说明", PATH_PANORAMA in preview["signing"], preview["signing"])

    print("== 火车：判据只留一份（快照同步，2026-10-25）==")
    from_doc = segment_from_document(merged)
    check("从全景重建判据：3 列车 + 库存 + 缺口",
          len(from_doc.get("trains") or []) == 3
          and from_doc.get("stock", {}).get(201003) == 6
          and isinstance(from_doc.get("demand"), dict), str(list(from_doc)))
    check("没有 127 段的全景 → 返回空（不许拿空数据覆盖）",
          segment_from_document({"result": 1, "messages": [{"msg_type": 3}]}) == {})
    check("train_list 为空 → 也返回空", segment_from_document(
        {"result": 1, "messages": [{"msg_type": MSG_TRAIN, "train_list": []}]}) == {})

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "checkin_state.json"
        # 先造一份「自动通道刚跑过」的状态：checked_at / 动作记录 / 旧 skips 都有
        seed = {"farm_train": {"checked_at": "2026-10-24 09:00:00",
                               "collects": [{"train_item_id": 700201, "slot_ids": [2]}],
                               "loads": [], "status": "success",
                               "skips": [{"train_item_id": 700201, "slot": 3,
                                          "reason": "库存 0/6，缺 6"}]}}
        state_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
        synced = sync_snapshot(merged, path=state_file)
        check("同步后判据来自全景（3 列车 / 有 demand）",
              len(synced.get("trains") or []) == 3 and bool(synced.get("demand")))
        check("★ checked_at 不动（否则 10 分钟兜底永远到不了点）",
              synced.get("checked_at") == "2026-10-24 09:00:00", str(synced.get("checked_at")))
        check("同步时刻单独记在 data_at",
              bool(synced.get("data_at")) and synced.get("data_source") == "panorama")
        check("上一轮动作记录留着（collects）", len(synced.get("collects") or []) == 1)
        check("旧库存算出的 skips 被清掉（已过期）", "skips" not in synced)
        before = state_file.read_text(encoding="utf-8")
        again = sync_snapshot(merged, path=state_file)
        check("同一份数据再同步 → 一个字都不改（指纹命中）",
              state_file.read_text(encoding="utf-8") == before,
              f"{len(before)} → {len(state_file.read_text(encoding='utf-8'))}")
        check("指纹相同的返回值仍是落盘那份", again.get("data_at") == synced.get("data_at"))

    # 收尾：还原测试钩子
    TRANSPORT = original
    WATCH_PATH_OVERRIDE = original_watch

    total = passed + failed
    print(f"\n{passed}/{total} 项通过")
    return 0 if failed == 0 else 1


# ============================================================================
# 八、命令行
# ============================================================================

def main(argv: list[str] | None = None) -> int:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    args = set(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        segment = state_of()
        if not segment:
            print("还没查过火车。")
            return 0
        print(f"{describe(segment)}\n")
        for row in rows(segment=segment):
            slot = f"车厢 {row['slot']}" if row["slot"] else "—"
            print(f"  {row['train']}｜{row['train_status']}｜{slot}｜"
                  f"{row['item']}×{row['count']}（库存 {row['stock']}）｜"
                  f"{row['box_status']}｜{row['note']}")
        print(f"\n落盘时间：{segment.get('checked_at')}")
        return 0
    if "--watch" in args:
        watch = load_watch()
        print(f"名单文件：{watch_path()}（{'存在' if watch_path().is_file() else '还没建'}）")
        print(f"总开关：{'开' if watch['enabled'] else '关'}｜"
              f"自动装箱：{'开' if watch['auto_load'] else '关'}｜"
              f"缺货排产：{'开' if watch['auto_produce'] else '关'}｜"
              f"单轮上限：{watch['max_loads']} 节")
        if watch["items"]:
            print("只装名单里的：" + "、".join(f"{entry['name']}（{entry['item_id']}）"
                                            for entry in watch_rows(watch)))
        else:
            print("名单为空 = 车厢要什么装什么（不限制种类）")
        return 0

    if "--check" in args:
        snap = fetch_panorama()
        print(snap.get("message") or trains_text(snap.get("trains") or []))
        if snap["status"] != "success":
            return 1
        watch = load_watch()
        print(f"\n库存：{len(snap['stock'])} 种")
        for row in rows(snap.get("trains") or []):
            slot = f"车厢 {row['slot']}" if row["slot"] else "—"
            print(f"  {row['train']}｜{row['train_status']}｜{slot}｜"
                  f"{row['item']}×{row['count']}（库存 {row['stock']}）｜"
                  f"{row['box_status']}｜{row['note']}")
        plan_c = plan_collect(snap.get("trains") or [])
        plan_l = plan_load(snap.get("trains") or [], snap["stock"], watch)
        print(f"\n会领 {len(plan_c['collects'])} 列：")
        for one in plan_c["collects"]:
            print(f"  ✔ {one['slots']}｜{one['item_text']}｜+{one['coin']} 金币"
                  f" +{one['exp']} 经验")
        print(f"会装 {len(plan_l['loads'])} 节（库存不够的不会发）：")
        for one in plan_l["loads"]:
            print(f"  ✔ {one['train_item_id']} 车厢 {one['slot']}｜{one['name']}×{one['count']}")
        for one in plan_l["skips"]:
            print(f"  · {one.get('train_item_id')} 车厢 {one.get('slot')}｜{one.get('reason')}")
        gaps = demand_of(snap.get("trains") or [], snap["stock"])
        if gaps:
            print("待生产（按车厢需求量，不看物品上限）：" + "、".join(
                f"{item_label(item_id)}×{count}" for item_id, count in gaps.items()))
        return 0

    if "--run" in args:
        result = auto_run()
        print(result["message"])
        for one in result.get("collects") or []:
            print(f"  ✔ 领奖 {one['slots']}｜约 +{one['coin']} 金币 +{one['exp']} 经验")
        for one in result.get("loads") or []:
            print(f"  ✔ 装箱 {one['train_item_id']} 车厢 {one['slot']}｜"
                  f"{one['name']}×{one['count']}")
        for line in (result.get("production") or {}).get("notes") or []:
            print(f"  · {line}")
        return 0 if result["status"] in ("success", "skipped") else 1

    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
