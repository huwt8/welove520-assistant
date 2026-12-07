#!/usr/bin/env python3
"""恋人空间 —— 订单：获取 / 提交 / 等完成 / 领奖 / 删除（+ 自动化）。

⚠ **这是写操作**（提交会真的扣掉仓库里的货、领奖会真的加金币经验）。纪律与其他脚本一致：

* **默认 dry-run**：不加 `--send` 只打印将要发出的请求（含新 ts 与实时算出的 sig）。
* **数据来自数据库**：订单来自 `order_board` 实时板（panorama msg 15 与 `order/query` 都会刷新它）；
  仓库库存来自当前快照的 `farm_warehouse_item`。
* **ts 逐条新取、sig 逐条重算**：绝不复用旧 ts / 旧签名。
* **发包前本地校验**：库存够不够、这单是不是已经提交过、状态对不对，全在本地算清；
  不够就一条都不发（绝不靠「服务端会拦」兜底）。
* **不重试**：任一请求失败（非 200 或 result!=1）立即停止。
* **不用彩虹币**：`by_rainbow_coin` 恒为 0（缺货就本地拦下；客户端缺货时会弹「用彩虹币补齐」，
  我们不花这个钱）。
* **订单接口不吃 panorama 节流**（那是采集频控），但有自己的轻量闸门
  `ORDER_QUERY_MIN_MS`（默认 3 秒）：`--watch` 再勤也不会 1 秒一问。

完整流程（#22559 → #22562 → #22606 → #22607 实证）
--------------------------------------------------
    ① 取订单   POST /v1/game/farm/order/query            无业务参数
               → msg 15  orders[]：槽位 1~7，status 0=待提交 / 1=已完成待领奖
               → msg 226 orderCount + boxList（订单板每日奖励状态）

    ② 提交     POST /v1/game/farm/order/accomplish       order_id + by_rainbow_coin=0
               → msg 47  该槽位的**下一单**（新 order_id）
               → msg 102 warehouses[].items_cost = 服务端**实扣**的货
               → msg 226 orderCount=1

    ③ 等几秒   服务端把这一单标记成完成；客户端靠下一次 query 看到 status=1
               （#22562 提交 → #22606 查询相隔约 19 秒，回来时 status 已是 1）

    ④ 领奖     POST /v1/game/farm/order/reward           order_id
               → msg 45  ORDER_REWARD（无字段；客户端据此把 status=1 的那单从板上摘掉）
               → msg 103 exp_inc / gold_inc（`exp_bonus`/`gold_bonus` 是每日订单板加成，仅界面展示）

    ⑤ 删除     POST /v1/game/farm/order/refuse           order_id
               → msg 66  同一槽位**换成新单**（#22625：槽 5 换单，time_left=359 倒计时）

设备端口径（bundle main-index.js，全部对齐）
--------------------------------------------
* `ORDER_STATUS = { NORMAL: 0, READY: 1 }` —— **0 是服务端状态「进行中」，1 是「已完成待领奖」**；
  「能不能交」是客户端算的：`time_left <= 0` 且 `barn + storage` 的货都够 → READY；
* `finish()` 先奖励所有 `status == 1` 的单，再对选中的单发 `accomplish`；
* `onReward` 把**第一条** status=1 的单从板上摘掉（所以领奖响应不需要回传订单）；
* `onNext`/`onRefuse` 用响应里的新单**替换同槽位**那张。

命令清单
--------
    python order_lover.py                      # 只读：订单板 + 哪个能交 + 缺什么
    python order_lover.py --refresh            # 先取最新订单（写库，一次 order/query）
    python order_lover.py --run                # dry-run：算清「提交→等→领奖」要发的请求
    python order_lover.py --run --send         # 真跑一轮
    python order_lover.py --submit 2804851606 --send
    python order_lover.py --reward 2804851606 --send
    python order_lover.py --refuse 2804851876 --send     # 删除订单
    python order_lover.py --watch 60 --send              # 常驻（每 60s 一轮）
    python order_lover.py --apply-response data/responses/order-*.resp.txt
    python order_lover.py --selftest                      # 离线自检（不发包）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import catalog  # noqa: E402
import credentials  # noqa: E402
import lover_journal as journal  # noqa: E402  （操作日志）
from lover_api import (  # noqa: E402
    boxed, build_request_text, build_signed_body, post_raw, signing_payload,
)

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
OUT_DIR = paths.RESPONSES_DIR

# 四个端点：kind → (接口名, 完整路径)
ENDPOINTS = {
    "query": ("order/query", "/v1/game/farm/order/query"),
    "accomplish": ("order/accomplish", "/v1/game/farm/order/accomplish"),
    "reward": ("order/reward", "/v1/game/farm/order/reward"),
    "refuse": ("order/refuse", "/v1/game/farm/order/refuse"),
    # 订单板每日奖励（2026-10-31 用户抓包）：body 只有 `box_index=10|20`，
    # 响应 = msg 102（到手物品）+ msg 226（新的 orderCount / boxList）。
    "box": ("order/boxreward", "/v1/game/farm/order/boxreward"),
}
MODE_OF = {name: kind for kind, (name, _path) in ENDPOINTS.items()}
KIND_LABELS = {"query": "取订单", "accomplish": "提交订单", "reward": "领奖", "refuse": "删除订单",
               "box": "领订单板奖励"}

# 消息常量（bundle：`t.ORDER_INFO = 15, t.ORDER_REFUSE = 66, t.ORDER_FINISH = 44,
# t.ORDER_REWARD = 45, t.ORDER_QUICK_NEXT = 46, t.ORDER_NEXT = 47`）
MSG_ORDER_INFO = 15            # 订单板（query 响应）
MSG_ORDER_FINISH = 44          # 提交完成（也可能回这一张）
MSG_ORDER_REWARD = 45          # 领奖成功
MSG_ORDER_QUICK_NEXT = 46      # 快速刷新（看广告 / 道具）
MSG_ORDER_NEXT = 47            # 提交后该槽位的下一单
MSG_ORDER_REFUSE = 66          # 删除后该槽位的新单
MSG_ORDER_NEXT_TIME = 191      # 下一单的时间信息
MSG_ORDER_BOARD = 226          # 订单板统计（orderCount / boxList）
MSG_WAREHOUSE_CHANGE = 102     # 仓库变动（items_cost = 实扣 / items_inc = 到手）
MSG_EXP_GOLD = 103             # 经验/金币变动（领奖收益）

# ---- 订单板每日奖励（2026-10-31）----
#: 两个档位：当日完成 10 单 / 20 单各一个宝箱（`boxreward` 的 `box_index`）。
#: 抓包里 `orderCount=44` 时两档都在 `boxList` 里、`getStatus` 都是 2。
BOX_TIERS = (10, 20)
BOX_LOCKED = 0                 # 还没到这一档
BOX_READY = 1                  # 到档且没领 —— 唯一会发 `boxreward` 的状态
BOX_CLAIMED = 2                # 已领取（服务端说的，本地不再试）
BOX_STATE_LABELS = {BOX_LOCKED: "未达成", BOX_READY: "可领取", BOX_CLAIMED: "已领取"}
BOX_STATE_MISSING = "missing"  # `boxList` 里没有这一档：当作已领过（不去猜）
#: 每日奖励状态（`orderCount` + `boxList`）落在 meta 里：订单板是**活**的，
#: 不值得为它单独开表；meta 一个键就够，页面与预演都读它。
META_DAILY = "orders.daily"

# 订单状态（服务端下发；见模块 docstring）
STATUS_PENDING = 0             # 进行中（未提交）
STATUS_DONE = 1                # 已完成，等领奖
STATUS_LABELS = {STATUS_PENDING: "待提交", STATUS_DONE: "待领奖"}

BY_RAINBOW_COIN = 0            # 恒为 0：缺货就在本地拦下，绝不花彩虹币补齐

DEFAULT_MAX_ORDERS = 3         # 单轮最多提交几单
#: 2026-10-25 从 1 调到 3：一轮里已经把「取单 → 删单 → 补货」都做完了，
#: 只交一单等于每 45 秒才出一单 —— 板子上堆着 5 单可交时要 4 分钟才清完，
#: 用户看到的就是「有可提交的订单却一直不执行」。多交几单只多几条 accomplish，
#: 不再多发 query/reward，请求总量反而更省（每单的取单开销被摊薄）。
#: 单与单之间仍隔 `delay`（默认 1.5 秒），不是连发。
DEFAULT_WAIT = 10.0            # 提交后等几秒再查（服务端标记完成需要一点时间）
DEFAULT_DELAY = 1.5            # 两条请求之间的间隔
DEFAULT_TIMEOUT = 20.0
DEFAULT_SORT = "density"       # density|coin|exp|slot
ORDER_QUERY_MIN_MS = 3000      # 两次 order/query 的最小间隔（本地闸门，防「秒问」）
#: `accomplish` 与 `reward` 之间的**最小间隔**（毫秒）。客户端也是先交单、过一会儿再领，
#: 贴脸领奖（几百毫秒内交完就领）是最容易被看出「脚本」的动作之一，所以这里硬性兜住 10 秒。
#: 每条领奖请求发出前都会按「这单的 submit_ms」重新算还差多久，不靠上一次 sleep 估算。
REWARD_MIN_MS = 10_000
META_QUERY_AT = "orders.query.last_ms"
#: 服务端明确回「订单未到显示时间」时，本地把这单记进黑名单，**不再反复试删除**。
#:
#: 2026-10-17 实测：某个槽位的单会被 `order/refuse` 连续回 20145（error_msg 原文
#: 「订单未到显示时间」），四十几秒重试一次、一天刷出三十多条失败请求 —— 既删不掉，
#: 又白白留下「机器人在刷」的痕迹。这里记 10 分钟，到点自然解除。
META_REFUSE_BLOCK = "orders.refuse.blocked"
REFUSE_NOT_VISIBLE = 20145
REFUSE_BLOCK_MS = 600_000
SOURCE_PREFIX = "order"        # 落盘文件名前缀：order-<kind>-<ts>-<order_id>
CONFIG_HINT_WAIT = "服务端把订单标记成「已完成」需要几秒；太短会白查一次"


# ============================================================================
# 一、配置表取名字（只用于显示，算账不依赖它）
# ============================================================================

def name_of(item_id: object) -> str:
    """道具中文名（配置表没译好就返回空串）。"""
    try:
        return catalog.get_catalog().name(item_id)
    except Exception:  # noqa: BLE001 —— 配置表坏了不该让订单脚本挂掉
        return ""


def label_of(item_id: object) -> str:
    name = name_of(item_id)
    return f"{item_id} {name}" if name else str(item_id)


def human_ms(value: object) -> str:
    """毫秒 → 人话（`8 秒`、`3 分`、`已过 2 时`）。"""
    try:
        total = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "未知"
    negative = total < 0
    total = abs(total)
    seconds = total // 1000
    if seconds < 60:
        text = f"{seconds} 秒"
    elif seconds < 3600:
        text = f"{seconds // 60} 分"
    else:
        text = f"{seconds // 3600} 时" + (f" {seconds % 3600 // 60} 分" if seconds % 3600 else "")
    return f"已过 {text}" if negative else text


def fmt_ts(value: object) -> str:
    """毫秒时间戳 → `2026-10-17 10:33:19`（拿不到就说「未知」）。"""
    try:
        stamp = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000))


def _num(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ============================================================================
# 二、订单对象
# ============================================================================

@dataclass
class Order:
    """一张订单（服务端字段 + 我们自己算出来的「能不能交」）。"""

    order_id: int
    slot: int = 0
    buyer: int = 0
    coin: int = 0
    exp: int = 0
    exp_bonus: int = 0
    gold_bonus: int = 0
    status: int = STATUS_PENDING
    time_left: int = -1          # >0 = 还在倒计时（这时候交不了）
    desc_id: int = 0
    special: int = 0
    icon: int = 0
    items: list[dict] = field(default_factory=list)
    submitted: int = 0           # 本地标记：我们提交过它（服务端不下发）
    submit_ms: int | None = None
    appear_left_time: int | None = None

    # ---- 构造 ----
    @classmethod
    def from_row(cls, row: dict) -> "Order":
        """从 `order_board` 的一行（或响应里的一个订单对象）构造。"""
        items = [{"item_id": _num(i.get("item_id")), "count": _num(i.get("count")) or 0}
                 for i in (row.get("items") or []) if isinstance(i, dict)]
        return cls(
            order_id=int(_num(row.get("order_id")) or 0),
            slot=int(_num(row.get("slot")) or 0),
            buyer=int(_num(row.get("buyer")) or 0),
            coin=int(_num(row.get("coin")) or 0),
            exp=int(_num(row.get("exp")) or 0),
            exp_bonus=int(_num(row.get("exp_bonus")) or 0),
            gold_bonus=int(_num(row.get("gold_bonus")) or 0),
            status=int(_num(row.get("status")) or STATUS_PENDING),
            time_left=int(_num(row.get("time_left")) if _num(row.get("time_left")) is not None else -1),
            desc_id=int(_num(row.get("desc_id") if "desc_id" in row else row.get("descId")) or 0),
            special=int(_num(row.get("special")) or 0),
            icon=int(_num(row.get("icon")) or 0),
            items=[i for i in items if i["item_id"]],
            submitted=int(_num(row.get("submitted")) or 0),
            submit_ms=_num(row.get("submit_ms")),
            appear_left_time=_num(row.get("appear_left_time")),
        )

    @classmethod
    def from_json(cls, raw: dict) -> "Order":
        """从响应里的订单对象构造（键名是 `descId` 这种驼峰）。"""
        return cls.from_row(dict(raw))

    # ---- 属性 ----
    @property
    def total_items(self) -> int:
        return sum(int(i["count"]) for i in self.items)

    @property
    def density(self) -> float:
        """每份货换到的收益（金币+经验）—— 排序用。"""
        return (self.coin + self.exp) / self.total_items if self.total_items else 0.0

    @property
    def finished(self) -> bool:
        """服务端说「已完成，等领奖」。"""
        return self.status == STATUS_DONE

    @property
    def counting(self) -> bool:
        """还在倒计时（这时候交不了）。"""
        return self.time_left > 0

    @property
    def stale_submit(self) -> bool:
        """我们提交过、但服务端还没标完成 —— 这单**绝不能**再提交一次。"""
        return bool(self.submitted) and not self.finished

    def demand(self) -> dict[int, int]:
        """需求聚合：`{item_id: count}`。"""
        need: dict[int, int] = {}
        for item in self.items:
            need[int(item["item_id"])] = need.get(int(item["item_id"]), 0) + int(item["count"])
        return need

    def demand_text(self) -> str:
        return " + ".join(f"{label_of(i['item_id'])}×{i['count']}" for i in self.items) or "（无需求）"

    def income_text(self) -> str:
        bits = [f"金币 {self.coin}", f"经验 {self.exp}"]
        if self.gold_bonus:
            bits.append(f"额外金币 {self.gold_bonus}")
        if self.exp_bonus:
            bits.append(f"额外经验 {self.exp_bonus}")
        return " ".join(bits)

    def label(self) -> str:
        return f"槽 {self.slot} · 单 {self.order_id}"

    def describe(self) -> str:
        return f"{self.label()}（买家 {self.buyer}）{self.income_text()} ｜ 需求 {self.demand_text()}"


# ============================================================================
# 二·五、订单板每日奖励（boxList / boxreward，2026-10-31）
# ============================================================================

@dataclass
class Box:
    """订单板每日奖励的一个宝箱（`msg 226.boxList[]`）。"""

    box_index: int                      # 档位：10 / 20（完成多少单）
    get_status: int = BOX_LOCKED        # 0 未达成 / 1 可领 / 2 已领（服务端口径）
    item_id: int = 0                    # 固定奖励物品
    item_count: int = 0
    exp_inc: int = 0
    random_item_id: int = 0             # 随机奖励（0 = 没有）
    random_item_count: int = 0
    extra_items: list[dict] = field(default_factory=list)   # excavateRandomItems

    @classmethod
    def from_json(cls, raw: dict) -> "Box | None":
        index = _num(raw.get("boxIndex"))
        if not index:
            return None
        extra = []
        for item in raw.get("excavateRandomItems") or []:
            if not isinstance(item, dict):
                continue
            item_id, count = _num(item.get("item_id")), _num(item.get("quantity"))
            if item_id and count:
                extra.append({"item_id": int(item_id), "count": int(count)})
        return cls(box_index=int(index),
                   get_status=int(_num(raw.get("getStatus")) or 0),
                   item_id=int(_num(raw.get("itemId")) or 0),
                   item_count=int(_num(raw.get("itemCount")) or 0),
                   exp_inc=int(_num(raw.get("expInc")) or 0),
                   random_item_id=int(_num(raw.get("randomItemId")) or 0),
                   random_item_count=int(_num(raw.get("randomItemCount")) or 0),
                   extra_items=extra)

    def reward_text(self) -> str:
        """奖励写成人话（固定 + 随机 + 附加），只用于显示。"""
        bits = []
        if self.item_id and self.item_count:
            bits.append(f"{label_of(self.item_id)}×{self.item_count}")
        if self.random_item_id and self.random_item_count:
            bits.append(f"{label_of(self.random_item_id)}×{self.random_item_count}（随机）")
        bits += [f"{label_of(i['item_id'])}×{i['count']}" for i in self.extra_items]
        if self.exp_inc:
            bits.append(f"经验 {self.exp_inc}")
        return " + ".join(bits) or "（服务端没写奖励内容）"

    def label(self) -> str:
        return f"{self.box_index} 单宝箱"


def box_state(box: Box | None, order_count: int | None) -> str:
    """这一档现在什么状态：`ready` / `claimed` / `locked` / `missing`。

    **只认服务端的 `getStatus`**：`1` 才发请求（客户端就是按它点亮按钮的）。
    `orderCount` 只用来把「`getStatus=0` 但其实已经够单数」的情况标成 `unknown`
    —— 那是口径对不上，不是我们该替服务端做决定。
    """
    if box is None:
        return BOX_STATE_MISSING
    if box.get_status == BOX_CLAIMED:
        return "claimed"
    if box.get_status == BOX_READY:
        return "ready"
    if order_count is not None and int(order_count) >= box.box_index:
        return "unknown"          # 单数够了但服务端没说可领：显示原始状态，别自作主张
    return "locked"


def box_state_label(state: str) -> str:
    return {"ready": "可领取", "claimed": "已领取", "locked": "未达成",
            "unknown": "状态待定", BOX_STATE_MISSING: "无此档"}.get(state, state)


def plan_boxes(boxes: list[Box] | None, order_count: int | None,
               tiers: tuple[int, ...] = BOX_TIERS) -> list[dict]:
    """两档各一行：`{box_index, state, box, text}`（**不发包**，纯判定）。"""
    by_index = {box.box_index: box for box in (boxes or [])}
    out = []
    for tier in tiers:
        box = by_index.get(int(tier))
        state = box_state(box, order_count)
        text = f"{tier} 单档：{box_state_label(state)}"
        if state == "ready" and box is not None:
            text += f"（{box.reward_text()}）"
        out.append({"box_index": int(tier), "state": state, "box": box, "text": text})
    return out


def ready_boxes(boxes: list[Box] | None, order_count: int | None,
                tiers: tuple[int, ...] = BOX_TIERS) -> list[int]:
    """现在可以领的档位（升序）—— 只有 `getStatus=1` 的才算。"""
    return [row["box_index"] for row in plan_boxes(boxes, order_count, tiers)
            if row["state"] == "ready"]


def boxes_text(boxes: list[Box] | None, order_count: int | None,
               tiers: tuple[int, ...] = BOX_TIERS) -> str:
    """一句话：「已完成 44 单 ｜ 10 单档：已领取 ｜ 20 单档：已领取」。"""
    head = f"已完成 {int(order_count)} 单" if order_count is not None else "还没取过订单板"
    return head + " ｜ " + " ｜ ".join(row["text"] for row in plan_boxes(boxes, order_count, tiers))


def parse_boxes(doc: object) -> dict:
    """从响应里捞 `msg 226` → `{order_count, boxes, box_count, current_index, op_time, seen}`。"""
    data = {"order_count": None, "boxes": [], "box_count": None,
            "current_index": None, "op_time": None, "seen": False}
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict) or _num(message.get("msg_type")) != MSG_ORDER_BOARD:
            continue
        data["seen"] = True
        data["order_count"] = _num(message.get("orderCount")) if _num(
            message.get("orderCount")) is not None else data["order_count"]
        data["box_count"] = _num(message.get("boxCount")) or data["box_count"]
        data["current_index"] = _num(message.get("boxIndex")) or data["current_index"]
        data["op_time"] = _num(message.get("op_time")) or data["op_time"]
        for raw in message.get("boxList") or []:
            if isinstance(raw, dict):
                box = Box.from_json(raw)
                if box is not None:
                    data["boxes"].append(box)
    return data


def parse_gains(doc: object) -> list[dict]:
    """`msg 102` 的 `warehouses[].items_inc[]` → `[{item_id, count, category}]`（到手）。"""
    gains: list[dict] = []
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict) or _num(message.get("msg_type")) != MSG_WAREHOUSE_CHANGE:
            continue
        for house in message.get("warehouses") or []:
            if not isinstance(house, dict):
                continue
            for item in house.get("items_inc") or []:
                if not isinstance(item, dict):
                    continue
                item_id, count = _num(item.get("item_id")), _num(item.get("count"))
                if item_id and count:
                    gains.append({"item_id": int(item_id), "count": int(count),
                                  "category": _num(house.get("category"))})
    return gains


def daily_of(store) -> dict:
    """读 meta 里的每日奖励状态；没有 / 坏了 → 空壳（页面显示「还没取过」）。"""
    empty = {"order_count": None, "boxes": [], "at_ms": None}
    if store is None:
        return empty
    raw = store.get_meta(META_DAILY)
    if not raw:
        return empty
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return empty
    if not isinstance(data, dict):
        return empty
    boxes = []
    for item in data.get("boxes") or []:
        if isinstance(item, dict):
            box = Box.from_json({"boxIndex": item.get("box_index"),
                                 "getStatus": item.get("get_status"),
                                 "itemId": item.get("item_id"),
                                 "itemCount": item.get("item_count"),
                                 "expInc": item.get("exp_inc"),
                                 "randomItemId": item.get("random_item_id"),
                                 "randomItemCount": item.get("random_item_count"),
                                 "excavateRandomItems": [
                                     {"item_id": e.get("item_id"), "quantity": e.get("count")}
                                     for e in item.get("extra_items") or []]})
            if box is not None:
                boxes.append(box)
    return {"order_count": _num(data.get("order_count")), "boxes": boxes,
            "at_ms": _num(data.get("at_ms"))}


def save_daily(store, *, order_count=None, boxes: list[Box] | None = None,
               at_ms: int | None = None, **extra) -> dict:
    """写 meta 的每日奖励状态（`orderCount` + `boxList`）。"""
    if store is None:
        return {}
    payload = {
        "order_count": int(order_count) if order_count is not None else None,
        "boxes": [{"box_index": b.box_index, "get_status": b.get_status,
                   "item_id": b.item_id, "item_count": b.item_count,
                   "exp_inc": b.exp_inc, "random_item_id": b.random_item_id,
                   "random_item_count": b.random_item_count,
                   "extra_items": list(b.extra_items)} for b in (boxes or [])],
        "at_ms": int(at_ms if at_ms is not None else time.time() * 1000),
    }
    payload.update({k: v for k, v in extra.items() if v is not None})
    store.set_meta(META_DAILY, json.dumps(payload, ensure_ascii=False))
    return payload


# ============================================================================
# 三、库存与「能不能交」
# ============================================================================

def stock_map(store) -> dict[int, int]:
    """仓库现有库存 → `{item_id: count}`（**跨 category 求和**）。

    客户端判定的原式是 `barn.getItemCount(id) + storage.getItemCount(id)`，
    对应到我们库里就是「同一个 item_id 的 category=1（农作物/谷仓）与
    category=2（物品/仓库）都要算上」。
    """
    if store is None:
        return {}
    stock: dict[int, int] = {}
    for row in store.table_rows("farm_warehouse_item"):
        item_id = _num(row.get("item_id"))
        if item_id is None:
            continue
        stock[item_id] = stock.get(item_id, 0) + int(_num(row.get("count")) or 0)
    return stock


def shortage(order: Order, stock: dict[int, int], *,
             pending: dict[int, int] | None = None) -> list[dict]:
    """这单缺什么 → `[{item_id, need, have, inflight, short}]`（空 = 货够）。

    ⚠ 三量口径：`have` 是**现有量**（能不能交只看它），`inflight` 是**在产量**
    （不能交，但要告诉用户「再等等就有」）。`short` 只按现有算 —— 在产没入库交不了。
    """
    inflight_map = pending or {}
    out: list[dict] = []
    for item_id, need in sorted(order.demand().items()):
        have = int(stock.get(item_id) or 0)
        if have < need:
            out.append({"item_id": item_id, "need": need, "have": have,
                        "inflight": int(inflight_map.get(item_id) or 0),
                        "short": need - have})
    return out


def priority_items(store) -> list[int]:
    """当前订单**最缺**的货 → `[item_id, …]`（缺口大的排前面，同缺口按 ID）。

    用在哪：货仓只剩一两格时的**收货/排产优先级**。按 item_id 顺序收一堆订单
    不要的鸡蛋，订单会一直卡着（2026-10-18 实测：7 张单全缺牛奶，货仓 74/75）。

    口径（和 `shortage` 一致，别另立一套）：
    * 只算「还没交、还能交」的单 —— 已完成（等领奖）和我们已提交（`stale_submit`）
      都不算需求，否则库存已经被扣过一次，再算会凭空多出缺口；
    * 倒计时中的单**仍算需求**：货可以先备着；
    * 缺口按单累加（两张单都要 5 份牛奶 = 缺 10 份），排序按累加后的缺口。
    """
    if store is None:
        return []
    try:
        stock = stock_map(store)
        rows = store.order_board()
    except Exception:      # noqa: BLE001 —— 读不到订单不该让收货脚本挂掉
        return []
    total: dict[int, int] = {}
    for row in rows:
        try:
            order = Order.from_row(row)
        except Exception:  # noqa: BLE001
            continue
        if order.finished or order.stale_submit:
            continue
        for gap in shortage(order, stock):
            item = int(gap["item_id"])
            total[item] = total.get(item, 0) + int(gap["short"])
    return [item for item, _ in sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))]


def reward_wait_seconds(order: Order, *, now_ms: int | None = None,
                        min_ms: int = REWARD_MIN_MS) -> float:
    """这单**还要等多久**才能发 `reward`（已等够就 0）。

    口径是「本单的 `submit_ms` + 10 秒」—— 用库里的提交时刻算，不依赖上一次 sleep：
    上一轮提交、这一轮才领的单同样会被兜住，不会出现「交完立刻领」。
    没有 `submit_ms`（比如游戏里交的单）就返回 0，不拦。
    """
    if not order.submit_ms:
        return 0.0
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    left_ms = int(order.submit_ms) + int(min_ms) - now
    return max(0.0, left_ms / 1000.0)


def check_order(order: Order, stock: dict[int, int], *, now_ms: int | None = None,
                pending: dict[int, int] | None = None) -> tuple[str, str]:
    """判定这单现在该做什么 → `(code, 人话)`。

    code：`reward`（等领奖）/ `submit`（可交）/ `waiting`（倒计时中）/
    `submitted`（我们提交过、等完成）/ `short`（缺货）/ `unknown`。

    `pending` = 在产量（份）：**不影响「能不能交」**（在产没入库），只进提示文案 ——
    缺货时写清「另有 N 件在产」，免得用户以为要手工补。
    """
    if order.finished:
        return "reward", "已完成，可以领奖"
    if order.stale_submit:
        waited = (int(now_ms or time.time() * 1000) - int(order.submit_ms or 0)) / 1000
        return "submitted", f"已提交 {waited:.0f} 秒，等它完成（**不要重复提交**）"
    if order.counting:
        return "waiting", f"还要等 {human_ms(order.time_left * 1000)}（倒计时中，交不了）"
    gaps = shortage(order, stock, pending=pending)
    if gaps:
        return "short", "缺货：" + "、".join(
            f"{label_of(g['item_id'])} 差 {g['short']}（现有 {g['have']}/{g['need']}"
            + (f"，另有 {g['inflight']} 在产" if g.get("inflight") else "") + "）"
            for g in gaps)
    return "submit", "货齐，可提交"


def plan_submit(orders: list[Order], stock: dict[int, int], *, max_orders: int = DEFAULT_MAX_ORDERS,
                sort: str = DEFAULT_SORT) -> tuple[list[Order], list[str]]:
    """挑出这一轮要交的单 → `(清单, 说明)`。

    **库存是会被吃掉的**：客户端每交一单服务端就扣一次货，所以这里做**库存模拟** ——
    按收益密度从高到低挑，扣一份就少一份，后面那些货不够的单不会排进来
    （否则就是「第二单发出去必被拒」）。
    """
    notes: list[str] = []
    pool = [o for o in orders if check_order(o, stock)[0] == "submit"]
    for order in orders:
        code, why = check_order(order, stock)
        if code in ("short", "waiting", "submitted"):
            notes.append(f"跳过 {order.label()}：{why}")
    if not pool:
        return [], notes

    if sort == "coin":
        pool.sort(key=lambda o: (-o.coin, o.total_items, o.slot))
    elif sort == "exp":
        pool.sort(key=lambda o: (-o.exp, o.total_items, o.slot))
    elif sort == "slot":
        pool.sort(key=lambda o: (o.slot, o.order_id))
    else:                                   # density（默认）：每份货的收益最高
        pool.sort(key=lambda o: (-o.density, -o.coin - o.exp, o.total_items))

    picked: list[Order] = []
    virtual = dict(stock)
    for order in pool:
        if len(picked) >= max(1, int(max_orders)):
            notes.append(f"已达单轮上限 {max_orders} 单，剩下的下一轮再说")
            break
        gaps = shortage(order, virtual)
        if gaps:
            notes.append(f"跳过 {order.label()}：前面的单把这批货吃掉了 —— "
                         + "、".join(f"{label_of(g['item_id'])} 还差 {g['short']}" for g in gaps))
            continue
        for item_id, need in order.demand().items():
            virtual[item_id] = int(virtual.get(item_id) or 0) - need
        picked.append(order)
    return picked, notes


# ============================================================================
# 四、请求（不发包的那一半：算清楚要发什么）
# ============================================================================

@dataclass
class Batch:
    """一条将要发出的订单请求（dry-run 也照算，含新 ts 与签名）。"""

    kind: str
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str
    order_id: int | None = None

    @property
    def stem(self) -> str:
        return f"{SOURCE_PREFIX}-{self.kind}-{self.ts}-{self.order_id or 0}"

    @property
    def endpoint(self) -> str:
        return ENDPOINTS[self.kind][1]

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


def plan_batch(kind: str, *, order_id: int | None = None, by_rainbow_coin: int = BY_RAINBOW_COIN,
               token: str | None = None, fv: str | None = None,
               ts: int | None = None, box_index: int | None = None) -> Batch:
    """**不发包**，把「将要发出的那一条请求」算清楚（新 ts、新签名）。"""
    if kind not in ENDPOINTS:
        raise ValueError(f"未知订单操作：{kind}")
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params: dict = {}
    if kind == "accomplish":
        params = {"order_id": int(order_id or 0), "by_rainbow_coin": int(by_rainbow_coin)}
    elif kind in ("reward", "refuse"):
        params = {"order_id": int(order_id or 0)}
    elif kind == "box":
        # 抓包逐字：`box_index=10&access_token=…&fv=…&ts=…&sig=…`（只有这一个业务参数）
        if not box_index:
            raise ValueError("领订单板奖励必须给 box_index（10 / 20）")
        params = {"box_index": int(box_index)}
    body, body_params, used_ts = build_signed_body(ENDPOINTS[kind][0], params, real_token,
                                                   used_fv, ts=ts)
    return Batch(kind=kind, params=params, body=body, ts=used_ts,
                 signing_payload=signing_payload(ENDPOINTS[kind][0], body_params),
                 request_text=build_request_text(ENDPOINTS[kind][0], body)
                 .replace(real_token, credentials.mask(real_token)),
                 order_id=_num(order_id))


def verify_batch(batch: Batch, token: str | None = None, fv: str | None = None) -> None:
    """发送前的**本地自洽校验**：从 body 反推参数重算签名，必须与 body 里的 sig 一致。"""
    body_params: dict = {}
    for chunk in batch.body.split("&"):
        key, _, value = chunk.partition("=")
        body_params[key] = value
    again = signing_payload(ENDPOINTS[batch.kind][0], body_params)
    if again != batch.signing_payload or not batch.body.endswith(f"&sig={body_params['sig']}"):
        raise SystemExit("✗ 内部错误：body 与签名不自洽，已中止（没有发出任何请求）")


def send_batch(batch: Batch, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False) -> tuple[str, str, int, str, Path, Path]:
    """发**一条**请求（不重试），原始报文落盘 → `(请求原文, 响应原文, 状态码, 响应体, 两路径)`。"""
    request_text, response_text, status, payload = post_raw(
        ENDPOINTS[batch.kind][0], batch.body, timeout, use_proxy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    req_path = OUT_DIR / f"{batch.stem}.req.txt"
    resp_path = OUT_DIR / f"{batch.stem}.resp.txt"
    req_path.write_text(request_text + "\n", encoding="utf-8")
    resp_path.write_text(response_text + "\n", encoding="utf-8")
    journal.record(kind="order", action=f"{batch.label} {batch.order_id or ''}".strip(),
                   endpoint=batch.endpoint,
                   request_text=request_text, response_text=response_text,
                   status=status, payload=payload,
                   req_path=req_path, resp_path=resp_path, note=batch.stem)
    return request_text, response_text, status, payload, req_path, resp_path


# ============================================================================
# 五、解析响应
# ============================================================================

def parse_orders(doc: object) -> tuple[list[Order], int | None, int | None, list[int]]:
    """从任意订单响应里捞出订单 → `(订单列表, orderCount, op_time, 消息类型)`。

    两种形态都要吃：

    * `msg 15`：`{"msg_type":15, "orders":[…]}` —— 整块订单板；
    * `msg 47/66/44`：订单字段**直接在消息顶层**（`{"msg_type":47, "order_id":…, "slot":…}`），
      表示「这个槽位的下一单」。
    """
    orders: list[Order] = []
    order_count: int | None = None
    op_time: int | None = None
    types: list[int] = []
    messages = (doc.get("messages") if isinstance(doc, dict) else None) or []
    for message in messages:
        if not isinstance(message, dict):
            continue
        msg_type = _num(message.get("msg_type"))
        if msg_type is not None:
            types.append(msg_type)
        op_time = _num(message.get("op_time")) or op_time
        if msg_type == MSG_ORDER_BOARD:
            order_count = _num(message.get("orderCount"))
        rows = message.get("orders")
        if isinstance(rows, list):
            for raw in rows:
                if isinstance(raw, dict) and _num(raw.get("order_id")):
                    orders.append(Order.from_json(raw))
        elif msg_type in (MSG_ORDER_NEXT, MSG_ORDER_REFUSE, MSG_ORDER_FINISH) and _num(
                message.get("order_id")):
            orders.append(Order.from_json(message))
    return orders, order_count, op_time, types


def parse_costs(doc: object) -> list[dict]:
    """`msg 102` 的 `warehouses[].items_cost[]` → `[{item_id, count, category}]`（服务端实扣）。"""
    costs: list[dict] = []
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict) or _num(message.get("msg_type")) != MSG_WAREHOUSE_CHANGE:
            continue
        for house in message.get("warehouses") or []:
            if not isinstance(house, dict):
                continue
            for cost in house.get("items_cost") or []:
                if not isinstance(cost, dict):
                    continue
                item_id, count = _num(cost.get("item_id")), _num(cost.get("count"))
                if item_id is None or not count:
                    continue
                costs.append({"item_id": item_id, "count": count,
                              "category": _num(house.get("category"))})
    return costs


def parse_income(doc: object) -> dict:
    """`msg 103` 的收益 → `{gold_inc, exp_inc, exp_bonus, gold_bonus, op_time}`。"""
    income = {"gold_inc": 0, "exp_inc": 0, "exp_bonus": 0, "gold_bonus": 0, "op_time": None}
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict) or _num(message.get("msg_type")) != MSG_EXP_GOLD:
            continue
        income["op_time"] = _num(message.get("op_time"))
        for key in ("gold_inc", "exp_inc", "exp_bonus", "gold_bonus"):
            income[key] = int(_num(message.get(key)) or 0)
    return income


# ============================================================================
# 六、按响应回写数据库
# ============================================================================

@dataclass
class ApplyReport:
    """一次回写的结论（成功失败都返回，由调用方决定怎么报）。"""

    ok: bool = False
    applied: bool = False
    kind: str = ""
    order_id: int | None = None
    op_time: int | None = None
    synced: dict = field(default_factory=dict)      # sync_order_board 的计数
    new_orders: list[int] = field(default_factory=list)
    costs: list[dict] = field(default_factory=list)
    income: dict = field(default_factory=dict)
    gold_before: int | None = None
    gold_after: int | None = None
    mutations: list[int] = field(default_factory=list)
    log_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    daily: dict = field(default_factory=dict)       # msg 226（orderCount / boxList）
    gains: list[dict] = field(default_factory=list)  # msg 102 的 items_inc（领宝箱到手）

    def lines(self) -> list[str]:
        out: list[str] = []
        if self.synced:
            out.append(f"  订单板已对齐：新增 {self.synced.get('added', 0)}、"
                       f"更新 {self.synced.get('updated', 0)}、"
                       f"移除 {self.synced.get('removed', 0)}（共 {self.synced.get('total', 0)} 单）")
        for order_id in self.new_orders:
            out.append(f"  新单入板：{order_id}（同槽位的下一单）")
        for cost in self.costs:
            out.append(f"  扣货 -{cost['count']} × {label_of(cost['item_id'])}"
                       f"（{cost['before']} → {cost['after']}）")
        for gain in self.gains:
            out.append(f"  到手 +{gain['count']} × {label_of(gain['item_id'])}")
        if self.income and any(self.income.get(k) for k in
                               ("gold_inc", "exp_inc", "exp_bonus", "gold_bonus")):
            bits = [f"金币 +{self.income['gold_inc']}", f"经验 +{self.income['exp_inc']}"]
            if self.income.get("gold_bonus"):
                bits.append(f"额外金币 +{self.income['gold_bonus']}")
            if self.income.get("exp_bonus"):
                bits.append(f"额外经验 +{self.income['exp_bonus']}")
            out.append("  收益：" + "、".join(bits)
                       + (f"（金币 {self.gold_before} → {self.gold_after}）"
                          if self.gold_after is not None else ""))
        out += [f"  · {note}" for note in self.notes]
        out += [f"  ✗ {error}" for error in self.errors]
        return out

    def summary(self) -> str:
        if not self.ok:
            return "✗ 未回写：" + ("；".join(self.errors) or "（原因未知）")
        if not self.applied:
            return "（无需回写）"
        return (f"已回写：mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条"
                + (f" ｜ {KIND_LABELS.get(self.kind, self.kind)} {self.order_id}"
                   if self.order_id else ""))


def _order_from_board(store, order_id: int) -> Order | None:
    rows = store.order_board(slot=None) if store is not None else []
    for row in rows:
        if int(row.get("order_id") or 0) == int(order_id):
            return Order.from_row(row)
    return None


def _already_applied(store, key: str, report: "ApplyReport", what: str) -> bool:
    """这份响应是不是已经补过账了？（幂等键查 `order_log`）

    必须**在动数据之前**判断：提交会扣货、领奖会加金币，重复应用一次就是一次真实损失。
    已经补过的算成功（`ok=True`）但 `applied=False`，由调用方决定怎么显示。
    """
    rows = store.query("SELECT id FROM order_log WHERE source = ?", (key,))
    if not rows:
        return False
    report.notes.append(f"这份响应已经补过账了（order_log #{rows[0]['id']}，幂等键 {key}）"
                        f"—— 本次不重复{what}")
    report.applied = False
    report.ok = True
    return True


def apply_query(store, doc: object, *, at_ms: int | None = None) -> ApplyReport:
    """`order/query` 的响应 → **整块对齐**订单实时板。

    只有响应里真的有 `msg 15`（哪怕 `orders` 是空数组）才对齐 —— 否则一份不相干的
    响应就能把板子清空，太危险。
    """
    report = ApplyReport(kind="query")
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report
    orders, _count, op_time, types = parse_orders(doc)
    if MSG_ORDER_INFO not in types:
        report.errors.append("响应里没有 msg 15（ORDER_INFO）—— 不敢拿它清空订单板")
        return report
    report.op_time = op_time
    report.synced = store.sync_order_board([o.__dict__ | {"order_id": o.order_id,
                                                          "descId": o.desc_id,
                                                          "items": o.items} for o in orders],
                                           at_ms=op_time or at_ms, source="order/query")
    # 顺带把「每日奖励板」落下：`orderCount` 与 `boxList` 只在 msg 226 里出现，
    # 不落库的话页面和预演都得再发一次 query 才知道几单、两档领没领。
    box_data = parse_boxes(doc)
    if box_data["seen"]:
        save_daily(store, order_count=box_data["order_count"], boxes=box_data["boxes"],
                   at_ms=op_time or at_ms, box_count=box_data["box_count"],
                   current_index=box_data["current_index"])
        report.daily = box_data
    store.set_meta(META_QUERY_AT, int(at_ms or time.time() * 1000))
    report.applied = True
    report.ok = True
    return report


def apply_submit(store, doc: object, *, order: Order | None = None,
                 order_id: int | None = None, note: str = "",
                 request_ts: int | None = None) -> ApplyReport:
    """`order/accomplish` 的响应 → 扣货 + 新单入板 + 标记「已提交」+ 流水。"""
    report = ApplyReport(kind="accomplish", order_id=_num(order_id) or (order.order_id if order else None))
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），不回写")
        return report

    current = order or (_order_from_board(store, report.order_id) if report.order_id else None)
    orders, _count, op_time, types = parse_orders(doc)
    report.op_time = op_time
    # 幂等键优先用**请求 ts**：落盘文件名就是 `order-accomplish-<请求ts>-<订单>.resp.txt`，
    # 这样「补账」能从文件名直接算出同一个键（响应里的 op_time 与请求 ts 并不相等）。
    key = f"{SOURCE_PREFIX}:submit:{request_ts or op_time or 'unknown'}:{report.order_id}"
    # 幂等守卫：同一份响应补第二次会**再扣一遍货**，所以先按 source 查流水
    if _already_applied(store, key, report, "提交"):
        return report

    # 1) 同一槽位的「下一单」入板（msg 47；个别情况是 44）
    for fresh in orders:
        if report.order_id and fresh.order_id == report.order_id:
            continue                              # 万一响应把原单回显了，不当新单
        store.upsert_order({"order_id": fresh.order_id, "slot": fresh.slot, "buyer": fresh.buyer,
                            "coin": fresh.coin, "exp": fresh.exp,
                            "exp_bonus": fresh.exp_bonus, "gold_bonus": fresh.gold_bonus,
                            "status": fresh.status, "time_left": fresh.time_left,
                            "descId": fresh.desc_id, "special": fresh.special, "icon": fresh.icon,
                            "items": fresh.items},
                           at_ms=op_time, source="order/accomplish")
        report.new_orders.append(fresh.order_id)

    # 2) 原单标记「已提交，等完成」—— 这是本地状态（服务端不下发），
    #    也是「绝不重复提交」的唯一凭据。
    if report.order_id:
        rows = [row for row in store.order_board() if int(row["order_id"]) == report.order_id]
        if rows:
            store.mark_order(report.order_id, submitted=1,
                             submit_ms=op_time or int(time.time() * 1000),
                             note=note or "已提交，等完成")
        else:
            report.notes.append(f"板上已经没有 {report.order_id}（服务端可能已移除）—— "
                                "仍记流水，等下次取数对齐")

    # 3) 扣货：以响应 `items_cost` 为准（请求里只有 order_id，没有货）
    for cost in parse_costs(doc):
        rows = store.table_rows("farm_warehouse_item",
                                where={"item_id": cost["item_id"]}
                                if cost.get("category") is None else
                                {"category": cost["category"], "item_id": cost["item_id"]})
        if not rows:
            report.notes.append(f"仓库里没有 {cost['item_id']} {name_of(cost['item_id'])} 那一行，"
                                f"扣不掉 {cost['count']}（按响应记账，下次取数会自然校正）")
            continue
        before = int(_num(rows[0].get("count")) or 0)
        after = max(0, before - int(cost["count"]))
        if before < int(cost["count"]):
            report.notes.append(f"⚠ 响应扣了 {cost['count']} 份 {cost['item_id']}，"
                                f"但快照里只有 {before} 份 —— 按 0 记")
        mid = store.update_row("farm_warehouse_item",
                               {"category": rows[0]["category"], "item_id": cost["item_id"]},
                               {"count": after}, endpoint=ENDPOINTS["accomplish"][1],
                               status="applied",
                               note=f"订单 {report.order_id} 交货 -{cost['count']}")
        report.mutations.append(mid)
        report.costs.append({**cost, "before": before, "after": after})

    # 4) 流水（幂等键：同一份响应只记一笔）
    log_id, _fresh = store.log_order(
        kind="submit", order_id=report.order_id, slot=current.slot if current else None,
        buyer=current.buyer if current else None, coin=current.coin if current else None,
        exp=current.exp if current else None,
        items_cost=current.demand_text() if current else "",
        op_time=op_time, endpoint=ENDPOINTS["accomplish"][1], source=key,
        note=note or (f"新单 {','.join(str(x) for x in report.new_orders)}"
                      if report.new_orders else ""))
    if log_id:
        report.log_ids.append(log_id)

    report.applied = True
    report.ok = True
    return report


def apply_reward(store, doc: object, *, order: Order | None = None,
                 order_id: int | None = None, note: str = "",
                 request_ts: int | None = None) -> ApplyReport:
    """`order/reward` 的响应 → 出板 + 金币入账 + 流水。"""
    report = ApplyReport(kind="reward", order_id=_num(order_id) or (order.order_id if order else None))
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），不回写")
        return report

    current = order or (_order_from_board(store, report.order_id) if report.order_id else None)
    orders, _count, op_time, types = parse_orders(doc)
    income = parse_income(doc)
    report.op_time = income.get("op_time") or op_time
    report.income = income
    key = f"{SOURCE_PREFIX}:reward:{request_ts or report.op_time or 'unknown'}:{report.order_id}"
    if _already_applied(store, key, report, "领奖"):
        return report
    if MSG_ORDER_REWARD not in types:
        report.notes.append("响应里没有 msg 45（ORDER_REWARD）—— 服务端可能没认这次领奖，"
                            "但 result=1，仍按成功回写")

    if report.order_id:
        removed = store.drop_order(report.order_id)
        if not removed:
            report.notes.append(f"板上本来就没有 {report.order_id}（可能已被别处移除）")
    for fresh in orders:                      # 极少数情况下领奖会顺手带回一张新单
        store.upsert_order({"order_id": fresh.order_id, "slot": fresh.slot, "buyer": fresh.buyer,
                            "coin": fresh.coin, "exp": fresh.exp, "status": fresh.status,
                            "time_left": fresh.time_left, "descId": fresh.desc_id,
                            "items": fresh.items}, at_ms=report.op_time, source="order/reward")
        report.new_orders.append(fresh.order_id)

    # 金币：基础段 `gold_coin` 标量（客户端 `onChange` 只加 `gold_inc`）
    if income.get("gold_inc"):
        owner = store.scalar_owner("gold_coin")
        if owner is None:
            report.notes.append("快照里没有 gold_coin 标量，金币没有写回")
        else:
            seg, value = owner
            report.gold_before = _num(value)
            target = int(_num(value) or 0) + int(income["gold_inc"])
            mid = store.set_scalar(seg, "gold_coin", target, endpoint=ENDPOINTS["reward"][1],
                                   status="applied",
                                   note=f"订单 {report.order_id} 领奖 +{income['gold_inc']}")
            report.mutations.append(mid)
            report.gold_after = target

    log_id, _fresh = store.log_order(
        kind="reward", order_id=report.order_id, slot=current.slot if current else None,
        buyer=current.buyer if current else None, coin=current.coin if current else None,
        exp=current.exp if current else None, gold_inc=income.get("gold_inc"),
        exp_inc=income.get("exp_inc"), exp_bonus=income.get("exp_bonus"),
        gold_bonus=income.get("gold_bonus"), op_time=report.op_time,
        endpoint=ENDPOINTS["reward"][1], source=key, note=note or "")
    if log_id:
        report.log_ids.append(log_id)

    report.applied = True
    report.ok = True
    return report


def apply_box(store, doc: object, *, box_index: int, at_ms: int | None = None) -> ApplyReport:
    """`order/boxreward` 的响应 → 记到手物品 + 用响应里的 `msg 226` 更新两档状态。

    这个接口**没有**「单号」概念，所以流水不写 `order_log`（那是按订单记的），
    只更新 meta 的 `orders.daily`；本地也不替服务端改 `getStatus` —— 状态
    以响应里的 `boxList` 为准（没给就保持原样，下一次取单自然对齐）。
    """
    report = ApplyReport(kind="box")
    report.order_id = int(box_index) if box_index else None
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写")
        return report
    report.gains = parse_gains(doc)
    box_data = parse_boxes(doc)
    report.daily = box_data
    if store is not None:
        if box_data["seen"]:
            save_daily(store, order_count=box_data["order_count"], boxes=box_data["boxes"],
                       at_ms=at_ms, box_count=box_data["box_count"],
                       current_index=box_data["current_index"])
        else:
            # 响应里没带 msg 226：至少把「这一档领过了」记下来，免得下一轮又去点
            current = daily_of(store)
            boxes = list(current.get("boxes") or [])
            if not any(box.box_index == int(box_index) for box in boxes):
                boxes.append(Box(box_index=int(box_index), get_status=BOX_CLAIMED))
            else:
                for box in boxes:
                    if box.box_index == int(box_index):
                        box.get_status = BOX_CLAIMED
            save_daily(store, order_count=current.get("order_count"), boxes=boxes, at_ms=at_ms)
    report.applied = True
    report.ok = True
    return report


def claim_boxes(store, *, send: bool = False, sender=None, token: str | None = None,
                fv: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                use_proxy: bool = False, box_indexes: list[int] | None = None,
                delay: float = DEFAULT_DELAY, sleep=time.sleep,
                sink=None) -> RoundReport:
    """领订单板每日奖励：**只领 `getStatus=1` 的档**，一档一条 `boxreward`。"""
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：读不到 orderCount / boxList")
        return report
    daily = daily_of(store)
    order_count, boxes = daily.get("order_count"), daily.get("boxes") or []
    if order_count is None and not boxes:
        report.errors.append("还没取过订单板（缺 orderCount / boxList）—— 先取一次订单")
        return report
    ready = ready_boxes(boxes, order_count)
    if box_indexes:
        ready = [i for i in ready if int(i) in {int(x) for x in box_indexes}]
    if not ready:
        report.notes.append(boxes_text(boxes, order_count) + " —— 没有可领的档")
        return report
    for index, box_index in enumerate(ready):
        if not send:
            report.steps.append(Step(kind="box", batch=plan_batch(
                "box", box_index=box_index, token=token, fv=fv)))
            report.notes.append(f"dry-run：会领 {box_index} 单档")
            continue
        step = perform("box", token=token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                       sender=sender, sink=sink, box_index=box_index)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            return report          # 一档失败就停：多半是状态被别处改了
        applied = apply_box(store, step.doc, box_index=box_index)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            return report
        if index < len(ready) - 1:
            sleep(max(0.0, float(delay)))
    return report


def apply_refuse(store, doc: object, *, order: Order | None = None,
                 order_id: int | None = None, note: str = "",
                 request_ts: int | None = None) -> ApplyReport:
    """`order/refuse` 的响应 → 删掉这单 + 同槽位新单入板 + 流水。"""
    report = ApplyReport(kind="refuse", order_id=_num(order_id) or (order.order_id if order else None))
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    current = order or (_order_from_board(store, report.order_id) if report.order_id else None)
    orders, _count, op_time, types = parse_orders(doc)
    report.op_time = op_time
    key = f"{SOURCE_PREFIX}:refuse:{request_ts or op_time or 'unknown'}:{report.order_id}"
    if _already_applied(store, key, report, "删除"):
        return report
    if MSG_ORDER_REFUSE not in types:
        report.notes.append("响应里没有 msg 66（ORDER_REFUSE）—— 服务端可能没认这次删除，"
                            "但 result=1，仍按成功回写")

    if report.order_id:
        removed = store.drop_order(report.order_id)
        if not removed:
            report.notes.append(f"板上本来就没有 {report.order_id}")
    for fresh in orders:
        store.upsert_order({"order_id": fresh.order_id, "slot": fresh.slot, "buyer": fresh.buyer,
                            "coin": fresh.coin, "exp": fresh.exp,
                            "exp_bonus": fresh.exp_bonus, "gold_bonus": fresh.gold_bonus,
                            "status": fresh.status, "time_left": fresh.time_left,
                            "descId": fresh.desc_id, "special": fresh.special,
                            "icon": fresh.icon, "items": fresh.items},
                           at_ms=op_time, source="order/refuse")
        report.new_orders.append(fresh.order_id)
    if not report.new_orders:
        report.notes.append("响应里没有新单（msg 66）—— 这个槽位可能空着，等下次取数对齐")

    log_id, _fresh = store.log_order(
        kind="refuse", order_id=report.order_id, slot=current.slot if current else None,
        buyer=current.buyer if current else None, coin=current.coin if current else None,
        exp=current.exp if current else None, items_cost=current.demand_text() if current else "",
        op_time=op_time, endpoint=ENDPOINTS["refuse"][1], source=key,
        note=note or (f"换成新单 {report.new_orders[0]}" if report.new_orders else ""))
    if log_id:
        report.log_ids.append(log_id)

    report.applied = True
    report.ok = True
    return report


# ============================================================================
# 七、执行：单步 / 一轮 / 常驻
# ============================================================================

SENDER_OVERRIDE = None          # 自检注入点：不给 None 就走 send_batch


@dataclass
class Step:
    """一次发包（或一次「本该发包但没发」）的结果。"""

    kind: str
    batch: Batch | None = None
    doc: dict | None = None
    status: int = 0
    error: str = ""
    request_path: Path | None = None
    response_path: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.error and self.doc is not None and self.doc.get("result") == 1

    def describe(self) -> str:
        if self.error:
            return f"✗ {self.batch.label if self.batch else self.kind}：{self.error}"
        return f"✓ {self.batch.label if self.batch else self.kind}（HTTP {self.status}）"


def perform(kind: str, *, order_id: int | None = None, box_index: int | None = None,
            token: str | None = None,
            fv: str | None = None, timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
            sender=None, sink=None) -> Step:
    """算请求 → 自洽校验 → 发一次（不重试）→ 解析。**唯一会发包的地方。**"""
    batch = plan_batch(kind, order_id=order_id, box_index=box_index, token=token, fv=fv)
    verify_batch(batch, token=token, fv=fv)
    _emit(sink, f"→ {batch.label} {box_index or order_id or ''} ts={batch.ts}")
    send = sender or SENDER_OVERRIDE or send_batch
    try:
        _req, _resp, status, payload, req_path, resp_path = send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
        return Step(kind=kind, batch=batch, error=f"请求失败（不重试）：{type(error).__name__}: {error}")
    try:
        doc = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return Step(kind=kind, batch=batch, status=status,
                    error=f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]}",
                    request_path=req_path, response_path=resp_path)
    code = doc.get("result") if isinstance(doc, dict) else None
    step = Step(kind=kind, batch=batch, doc=doc if isinstance(doc, dict) else None,
                status=status, request_path=req_path, response_path=resp_path)
    if status != 200 or code != 1:
        hint = result_note(code)
        step.error = (f"未被受理（HTTP {status} result={code}{'，' + hint if hint else ''}）"
                      f"—— 不重试；报文 {resp_path.name}")
    return step


# 已知业务码 → 人话（遇到新的就往这里加；没有就返回空串）
RESULT_NOTES = {
    20007: "仓库已满（这是收获/入库的错，订单一般不会遇到）",
    30001: "参数不对（order_id 抄错？）",
    30002: "订单不存在（可能已被领奖/删除，先 --refresh）",
    30003: "订单还没完成，先等几秒再领奖",
    30004: "订单条件不满足（货不够 / 还在倒计时）",
    20145: "订单未到显示时间（这个槽位还没开放，删不了 —— 别反复试）",
}


def result_note(code: object) -> str:
    try:
        return RESULT_NOTES.get(int(code), "")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""


def refuse_blocked(store) -> dict[int, int]:
    """本地「删单暂停」黑名单：`{order_id: 到点毫秒}`（只读 meta，坏了就当空）。"""
    if store is None:
        return {}
    try:
        raw = store.get_meta(META_REFUSE_BLOCK) or ""
    except Exception:  # noqa: BLE001
        return {}
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    result: dict[int, int] = {}
    for key, value in loaded.items():
        try:
            result[int(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def block_refuse(store, order_id: object, *, now_ms: int | None = None,
                 hold_ms: int = REFUSE_BLOCK_MS) -> dict[int, int]:
    """把「删不掉」的单记进黑名单（保持 RELATIVE 的到点时刻，过期的顺手清掉）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    blocked = {oid: until for oid, until in refuse_blocked(store).items() if until > now}
    try:
        blocked[int(order_id)] = now + int(hold_ms)
    except (TypeError, ValueError):
        return blocked
    if store is not None:
        try:
            store.set_meta(META_REFUSE_BLOCK,
                           json.dumps({str(oid): until for oid, until in blocked.items()},
                                      sort_keys=True))
        except Exception:  # noqa: BLE001 —— 记不上最多是下次再试一次，别让功能挂掉
            pass
    return blocked


def _emit(sink, text: str) -> None:
    if sink is not None:
        sink(text)


def query_too_soon(store, *, now_ms: int | None = None, min_ms: int = ORDER_QUERY_MIN_MS) -> int:
    """距上次 `order/query` 还差多少毫秒（0 = 可以问）—— 本地轻量闸门。"""
    if store is None:
        return 0
    last = _num(store.get_meta(META_QUERY_AT))
    if not last:
        return 0
    elapsed = int(now_ms or time.time() * 1000) - last
    return max(0, int(min_ms) - elapsed)


@dataclass
class RoundReport:
    """一轮的结果（提交了几单、领了几单、赚了多少）。"""

    dry_run: bool = True
    steps: list[Step] = field(default_factory=list)
    applied: list[ApplyReport] = field(default_factory=list)
    submitted: list[int] = field(default_factory=list)
    rewarded: list[int] = field(default_factory=list)
    refused: list[int] = field(default_factory=list)
    produced: list[str] = field(default_factory=list)   # 自动补货排出去的任务（人话）
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def sent(self) -> int:
        return sum(1 for step in self.steps if step.batch is not None and not step.error)

    def lines(self) -> list[str]:
        out: list[str] = []
        for step in self.steps:
            out.append("  " + step.describe())
        for report in self.applied:
            out += report.lines()
        out += [f"  · {note}" for note in self.notes]
        out += [f"  ✗ {error}" for error in self.errors]
        return out

    def summary(self) -> str:
        gold = sum(int(r.income.get("gold_inc") or 0) for r in self.applied)
        exp = sum(int(r.income.get("exp_inc") or 0) for r in self.applied)
        return (f"{'（dry-run）' if self.dry_run else ''}"
                f"请求 {len(self.steps)} 条 ｜ 提交 {len(self.submitted)} 单 ｜ "
                f"领奖 {len(self.rewarded)} 单 ｜ 删除 {len(self.refused)} 单 ｜ "
                f"补货 {len(self.produced)} 项"
                + (f" ｜ 收益 金币+{gold} 经验+{exp}" if gold or exp else ""))


def run_round(store, *, send: bool = False, sender=None, token: str | None = None,
              fv: str | None = None, wait: float = DEFAULT_WAIT,
              max_orders: int = DEFAULT_MAX_ORDERS, delay: float = DEFAULT_DELAY,
              timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
              sort: str = DEFAULT_SORT, refresh: bool = True,
              sleep=time.sleep, sink=None, now_ms: int | None = None) -> RoundReport:
    """跑一轮完整流程：取订单 → 领已完成的 → 提交可交的 → 等几秒 → 再取 → 领奖。

    `send=False`（默认）只**算**请求不发送；两条请求之间 `delay` 秒，
    提交后等 `wait` 秒再查（服务端标记完成需要一点时间）。
    """
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：订单板与库存都读不到，无法规划")
        return report

    # ---- 1) 取订单（本地闸门：两次 query 至少隔 3 秒）----
    if refresh:
        gap = query_too_soon(store, now_ms=now_ms)
        if gap:
            report.notes.append(f"距上次取订单只有 {gap / 1000:.1f} 秒（下限 "
                                f"{ORDER_QUERY_MIN_MS / 1000:.0f} 秒）—— 本次先不取，用库里的板子")
        else:
            step = perform("query", token=token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                           sender=sender if send else None, sink=sink) if send else None
            if send:
                report.steps.append(step)
                if step.error:
                    report.errors.append(step.error)
                    return report
                applied = apply_query(store, step.doc, at_ms=now_ms)
                report.applied.append(applied)
                if applied.errors:
                    report.errors += applied.errors
                    return report
            else:
                # dry-run：也把将要发的 query 摆出来，方便对照
                report.steps.append(Step(kind="query", batch=plan_batch(
                    "query", token=token, fv=fv)))

    if not send:
        seeded = ensure_board(store)          # dry-run 不发包：从当前快照的 msg 15 借一份
        if seeded:
            report.notes.append(seeded)
    board = [Order.from_row(row) for row in store.order_board()]
    if not board:
        report.notes.append("订单板是空的 —— 先 `--refresh` 取一份最新订单")
        return report

    stock = stock_map(store)

    # ---- 2) 先把「已完成」的都领了（客户端 finish() 就是这么干的）----
    for order in [o for o in board if o.finished][:max(1, int(max_orders))]:
        if not send:
            report.steps.append(Step(kind="reward",
                                     batch=plan_batch("reward", order_id=order.order_id,
                                                      token=token, fv=fv)))
            report.rewarded.append(order.order_id)
            continue
        pause = reward_wait_seconds(order, now_ms=now_ms)
        if pause:
            report.notes.append(f"领奖 {order.order_id} 前再等 {pause:.1f} 秒"
                                f"（交单后至少 {REWARD_MIN_MS / 1000:g} 秒才领）")
            sleep(pause)
        step = perform("reward", order_id=order.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            return report
        applied = apply_reward(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            return report
        report.rewarded.append(order.order_id)
        sleep(max(0.0, float(delay)))

    # ---- 3) 挑可交的单（库存模拟，绝不重复交）----
    picks, notes = plan_submit(board, stock, max_orders=max_orders, sort=sort)
    report.notes += notes
    if not picks:
        report.notes.append("这一轮没有可提交的订单（货不够 / 都在倒计时 / 已提交等完成）")
        return report

    for order in picks:
        report.submitted.append(order.order_id)
        if not send:
            report.steps.append(Step(kind="accomplish",
                                     batch=plan_batch("accomplish", order_id=order.order_id,
                                                      token=token, fv=fv)))
            continue
        step = perform("accomplish", order_id=order.order_id, token=token, fv=fv,
                       timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            report.notes.append("已停止（不重试）：剩下的单下一轮再说")
            return report
        applied = apply_submit(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            return report
        sleep(max(0.0, float(delay)))

    if not send:
        report.notes.append(f"dry-run：{len(picks)} 单会依次提交，每单之间 {delay:g} 秒；"
                            f"提交后等 {wait:g} 秒再取一次订单，然后领奖")
        return report

    # ---- 4) 等几秒 → 再取一次 → 领奖 ----
    sleep(max(0.0, float(wait)))
    step = perform("query", token=token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                   sender=sender, sink=sink)
    report.steps.append(step)
    if step.error:
        report.errors.append(step.error)
        report.notes.append("已提交的单还在板上等完成，下一轮会先领它")
        return report
    applied = apply_query(store, step.doc)
    report.applied.append(applied)

    board = [Order.from_row(row) for row in store.order_board()]
    finished = [o for o in board if o.finished]
    for order in finished:
        if order.order_id not in report.submitted and report.rewarded:
            pass                                   # 别的单也一起领（客户端就是全领）
        pause = reward_wait_seconds(order)
        if pause:
            report.notes.append(f"领奖 {order.order_id} 前再等 {pause:.1f} 秒（交单后满 "
                                f"{REWARD_MIN_MS / 1000:g} 秒才领）")
            sleep(pause)
        step = perform("reward", order_id=order.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            continue                               # 领奖失败不影响其它单
        applied = apply_reward(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.ok:
            report.rewarded.append(order.order_id)
        sleep(max(0.0, float(delay)))

    still = [o for o in board if o.stale_submit]
    if still:
        report.notes.append("还在等完成的：" + "、".join(o.label() for o in still)
                            + f"（已等 {wait:g} 秒；服务端慢的话下一轮再领）")
    return report


def auto_round(store, *, send: bool = False, sender=None, token: str | None = None,
               fv: str | None = None, wait: float = DEFAULT_WAIT,
               delay: float = DEFAULT_DELAY, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False, sort: str = DEFAULT_SORT, refresh: bool = True,
               sleep=time.sleep, sink=None, now_ms: int | None = None,
               auto_delete: bool = True, auto_produce: bool = True,
               submit: bool = True,
               max_delete: int | None = None, max_produce_tasks: int = 6,
               max_orders: int = DEFAULT_MAX_ORDERS,
               produce_sender=None) -> RoundReport:
    """**自动一轮**：取单 → 领奖 → 按规则删单 → 缺货自动生产 → 逐个提交 → 再领奖。

    与 `run_round` 的区别就三件事（也是这一版新增的三条纪律）：

    1. **一轮最多交 `max_orders` 单**（默认 3，2026-10-25 从 1 调上来：只交一单时
       板子上 5 单可交要排队 4 分钟，用户看到的就是「有可交的单却不执行」）；
       单与单之间隔 `delay`，两轮之间再由调用方控制间隔；
    2. **自动删单**：按 `store_policy.rules` 的三条规则（名单 / 零库存且不自动生产 /
       预计超过 n 小时）先删掉没救的单，再谈提交 —— 删单本身也限量
       （默认 `store_policy.MAX_DELETE_PER_ROUND`，名单命中的单**不受这个数限制**，
       否则「删一单换一张同样命中名单的新单」永远清不完）；
    3. **自动补货**：把「留下来的单」缺的东西交给 `store_policy.plan_production`，
       遵守仓库上下限与自动生产开关，同一份原料不会被排两次。

    多条请求之间统一 `delay` 秒；删单/排产/种植/提交各算一条，整轮不会像脚本。
    """
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：订单板与库存都读不到，无法规划")
        return report

    import store_policy as sp

    # 默认「每轮删几单」跟预演/页面同一口径（`store_policy.MAX_DELETE_PER_ROUND`）
    max_delete = sp.MAX_DELETE_PER_ROUND if max_delete is None else int(max_delete)

    # ---- 1) 取订单（本地闸门：两次 query 至少隔 3 秒）----
    if refresh:
        gap = query_too_soon(store, now_ms=now_ms)
        if gap:
            report.notes.append(f"距上次取订单只有 {gap / 1000:.1f} 秒（下限 "
                                f"{ORDER_QUERY_MIN_MS / 1000:.0f} 秒）—— 本次先用库里的板子")
        else:
            if send:
                step = perform("query", token=token, fv=fv, timeout=timeout,
                               use_proxy=use_proxy, sender=sender, sink=sink)
                report.steps.append(step)
                if step.error:
                    report.errors.append(step.error)
                    return report
                applied = apply_query(store, step.doc, at_ms=now_ms)
                report.applied.append(applied)
                if applied.errors:
                    report.errors += applied.errors
                    return report
            else:
                report.steps.append(Step(kind="query", batch=plan_batch("query", token=token,
                                                                        fv=fv)))

    if not send:
        seeded = ensure_board(store)          # dry-run 不发包：从当前快照的 msg 15 借一份
        if seeded:
            report.notes.append(seeded)
    board = [Order.from_row(row) for row in store.order_board()]
    if not board:
        report.notes.append("订单板是空的 —— 先取一份最新订单")
        return report

    # ---- 2) 先把「已完成」的都领了（交单未满 10 秒的会先等够）----
    for order in [o for o in board if o.finished]:
        report.rewarded.append(order.order_id)
        if not send:
            report.steps.append(Step(kind="reward", batch=plan_batch(
                "reward", order_id=order.order_id, token=token, fv=fv)))
            continue
        pause = reward_wait_seconds(order)
        if pause:
            report.notes.append(f"领奖 {order.order_id} 前再等 {pause:.1f} 秒（交单后满 "
                                f"{REWARD_MIN_MS / 1000:g} 秒才领）")
            sleep(pause)
        step = perform("reward", order_id=order.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            return report
        applied = apply_reward(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            return report
        sleep(max(0.0, float(delay)))

    board = [Order.from_row(row) for row in store.order_board()]
    pending = [o for o in board if not o.finished]

    # ---- 3) 自动删单（三条规则）----
    # 服务端回过 20145「订单未到显示时间」的槽位：**别再反复试**（删不掉，还白刷请求）。
    # 本地记一笔 10 分钟的黑名单，到点自动解除（见 block_refuse / refuse_blocked）。
    blocked = refuse_blocked(store)
    if blocked:
        now_block = int(now_ms if now_ms is not None else time.time() * 1000)
        still = {oid: until for oid, until in blocked.items() if until > now_block}
        skipped = [o for o in pending if o.order_id in still]
        if skipped:
            report.notes.append(f"跳过 {len(skipped)} 单：服务端说「未到显示时间」，"
                                f"10 分钟内不再尝试删除（{', '.join(str(o.order_id) for o in skipped)}）")
        pending = [o for o in pending if o.order_id not in still]

    policies_map = sp.policies(store)
    rules_map = sp.rules(store)
    stock_now = stock_map(store)
    factories = sp.factory_list(store)
    free_field_ids = [int(row["id"]) for row in sp.free_fields(store)]
    all_fields = sp.field_total(store)

    to_delete: list[tuple[Order, list[str]]] = []
    if auto_delete:
        pending_map = sp.pending(store, factories=factories)   # 在产（份）：删单判定要扣
        for order in pending:
            verdict = sp.judge_order(order, stock_now=stock_now, policies_map=policies_map,
                                     factories=factories, fields=free_field_ids,
                                     rules_map=rules_map, pending_now=pending_map,
                                     field_total=all_fields)
            if verdict["delete"]:
                to_delete.append((order, verdict["reasons"]))
        # 名单命中的单最优先，其次零库存，最后超时（否则名单单可能永远排不上号）
        to_delete.sort(key=lambda pair: (0 if "；".join(pair[1]).startswith("名单") else 1,
                                         0 if "零库存" in "；".join(pair[1]) else 1))
    # 本轮删几单：常规上限，但**名单命中多少就至少放多少**（最多 7 个槽位）
    named = sum(1 for _o, reasons in to_delete
                if "；".join(reasons).startswith("名单"))
    quota = min(sp.MAX_DELETE_HARD_CAP, max(0, int(max_delete), named))
    def _delete_orders(pairs: list) -> int:
        """把这一批删掉 → **真正删掉了几条**（20145 与失败都**不占**本轮额度）。

        2026-11-19 改：以前按「尝试次数」计数，于是一条永远 20145 的槽位每轮都白吃
        一个额度，把能删的单挤到下一轮。现在只有 `apply_refuse` 真的落地才算一条。
        """
        done = 0
        for order, reasons in pairs:
            report.notes.append(f"自动删单 {order.order_id}（槽 {order.slot}）："
                                f"{'；'.join(reasons)}")
            report.refused.append(order.order_id)
            if not send:
                report.steps.append(Step(kind="refuse", batch=plan_batch(
                    "refuse", order_id=order.order_id, token=token, fv=fv)))
                done += 1
                continue
            step = perform("refuse", order_id=order.order_id, token=token, fv=fv,
                           timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
            report.steps.append(step)
            if step.error:
                code = _num((step.doc or {}).get("result")) if isinstance(step.doc, dict) else None
                if code == REFUSE_NOT_VISIBLE:
                    # 20145「订单未到显示时间」是**这一单删不了**，不是这一轮失败：
                    # 记账 → 本地黑名单 10 分钟 → 继续删别的、继续交单。
                    # 以前把它塞进 report.errors，整轮就判 failed → 退避 120s×2^n
                    # （最长 10 分钟）→ 板子上可交的单被一条删不掉的单拖住。
                    # 2026-10-25 两天日志实测：订单通道 110 次失败里 109 次是它。
                    block_refuse(store, order.order_id)
                    report.notes.append(f"订单 {order.order_id} 未到显示时间"
                                        f"（槽位未开放）→ 本地暂停删它 10 分钟")
                    continue
                report.errors.append(step.error)
                continue
            applied = apply_refuse(store, step.doc, order=order, request_ts=step.batch.ts)
            report.applied.append(applied)
            if applied.errors:
                report.errors += applied.errors
            else:
                done += 1
            sleep(max(0.0, float(delay)))
        return done

    def _rank(pairs: list) -> list:
        """名单命中 → 零库存 → 超时（名单单绝不能排在后面等下一轮）。"""
        return sorted(pairs, key=lambda pair: (
            0 if "；".join(pair[1]).startswith("名单") else 1,
            0 if "零库存" in "；".join(pair[1]) else 1))

    spent = _delete_orders(_rank(to_delete)[:quota])
    if send and auto_delete and spent < quota:
        # 删掉一单后服务端会在**同一槽位换一张新单**（可能还是名单里那件货）。
        # 不当场再看一眼，新单就要等下一轮（订单通道 10 分钟）—— 看起来就是
        # 「命中名单却一直不删」。这里把换新后的板子再判一次，本轮的额度还有就接着删。
        touched = set(report.refused)
        # ⚠ 2026-11-19 修死循环：`pending` 在第一遍删单前已经按黑名单过滤过，
        # 但这一遍是**直接读 order_board** 的 —— 上一轮被判 20145 的单不在 `touched` 里，
        # 于是每轮都被重新判成「该删」→ 再发一次 refuse → 再吃 20145 → 再拉黑 10 分钟。
        # 结果就是「同一单每轮必撞一次」，594 号两天里 20145 累计 3022 次。
        # 这里补上同一份黑名单（重新读：第一遍刚拉黑的也在里面）。
        blocked_now = refuse_blocked(store)
        now_again = int(now_ms if now_ms is not None else time.time() * 1000)
        still_now = {oid: until for oid, until in blocked_now.items() if until > now_again}
        pending_map = sp.pending(store, factories=factories)
        again: list[tuple[Order, list[str]]] = []
        held = 0
        for order in [o for o in (Order.from_row(row) for row in store.order_board())
                      if not o.finished and o.order_id not in touched]:
            if order.order_id in still_now:
                held += 1
                continue
            verdict = sp.judge_order(order, stock_now=stock_map(store),
                                     policies_map=policies_map, factories=factories,
                                     fields=free_field_ids, rules_map=rules_map,
                                     pending_now=pending_map, field_total=all_fields)
            if verdict["delete"]:
                again.append((order, verdict["reasons"]))
        if held:
            report.notes.append(f"跳过 {held} 单：服务端说「未到显示时间」，"
                                "10 分钟内不再尝试删除（换新单也不重试）")
        if again:
            report.notes.append(f"删单后服务端换了新单：其中 {len(again)} 单又命中规则，"
                                f"本轮接着删（不等到下一轮）")
            spent += _delete_orders(_rank(again)[:max(0, quota - spent)])
    if len(to_delete) > quota:
        report.notes.append(f"本轮还该删 {len(to_delete) - quota} 单，"
                            f"按纪律（每轮最多 {quota} 单）留到下一轮")
    if not send and report.refused:
        # dry-run 没真的删 → 板子上还在；排产/提交要按「假设已删」来算，否则会白算需求
        pending = [o for o in pending if o.order_id not in set(report.refused)]
    board = [Order.from_row(row) for row in store.order_board()]
    pending = [o for o in board if not o.finished]

    # ---- 4) 自动生产：只补「留下来的单」缺的东西 ----
    # 2026-11-19 改口径（用户报「订单交得慢」）：
    #   * **不再要求这件货有策略行**（`policies_map` 里没有 = 以前直接跳过 →
    #     9 个订单缺口里有 1 个因为「没策略」永远补不上）；
    #   * **不受 max_count 上限限制** —— 上限的意思是「别囤太多」，不是
    #     「订单缺货也不许做」。订单缺口按现有量算，缺多少补多少；
    #   * 只尊重用户**显式关掉**的自动生产（`auto_produce=False`）。
    if auto_produce and pending:
        stock_now = stock_map(store)
        demand: dict[int, int] = {}
        for order in pending:
            for gap in shortage(order, stock_now):
                item_id, short = int(gap["item_id"]), int(gap["short"])
                policy = policies_map.get(item_id)
                if policy is not None and not policy.auto_produce:
                    continue
                if short > 0:
                    demand[item_id] = demand.get(item_id, 0) + short
        if demand:
            gaps_text = "、".join(f"{name_of(iid)} 缺{n}" for iid, n
                                 in sorted(demand.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
            report.notes.append(f"按订单缺口排产：{gaps_text}")
            tasks, plan_notes = sp.plan_production(store, demand=demand,
                                                   policies_map=policies_map,
                                                   max_tasks=max_produce_tasks)
            report.notes += plan_notes
            if tasks:
                exec_report = sp.run_tasks(store, tasks, send=send, token=token, fv=fv,
                                           timeout=timeout, use_proxy=use_proxy,
                                           sender=produce_sender, sleep=sleep, sink=sink)
                report.produced += exec_report.done
                report.notes += exec_report.notes
                report.errors += exec_report.errors
                if send and exec_report.sent:
                    sleep(max(0.0, float(delay)))
        else:
            report.notes.append("这一轮没有可排的缺口（要么已有在产、要么得等养殖收产物 / "
                                "等工厂建好，见上面的说明）")

    # ---- 5) 逐个提交：这一轮最多交 `max_orders` 单（默认 3）----
    if not submit:
        report.notes.append("cleanup 模式：只按规则删单，不提交（待领奖的已先领掉）")
        return report
    stock_now = stock_map(store)
    limit = max(1, int(max_orders))
    picks, plan_notes = plan_submit(pending, stock_now, max_orders=limit, sort=sort)
    report.notes += plan_notes
    if not picks:
        report.notes.append("这一轮没有可提交的订单（货不够 / 都在倒计时 / 已提交等完成）")
        return report
    if not send:
        for order in picks:
            report.submitted.append(order.order_id)
            report.steps.append(Step(kind="accomplish", batch=plan_batch(
                "accomplish", order_id=order.order_id, token=token, fv=fv)))
        report.notes.append(
            f"dry-run：这一轮会提交 {len(picks)} 单"
            f"（单轮上限 {limit}；每单之间隔 {float(delay):g} 秒，提交完统一等 "
            f"{float(wait):g} 秒再查一次领奖）")
        return report
    # 逐单发：一单被拒就**停手**（剩下的多半是同一个原因，继续发只是刷失败）
    for index, order in enumerate(picks):
        report.submitted.append(order.order_id)
        step = perform("accomplish", order_id=order.order_id, token=token, fv=fv,
                       timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            break
        applied = apply_submit(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            break
        if index < len(picks) - 1:
            sleep(max(0.0, float(delay)))
    if not report.applied:
        return report

    # ---- 6) 等几秒 → 再取一次 → 领奖 ----
    sleep(max(0.0, float(wait)))
    step = perform("query", token=token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                   sender=sender, sink=sink)
    report.steps.append(step)
    if step.error:
        report.errors.append(step.error)
        report.notes.append("已提交的单还在板上等完成，下一轮会先领它")
        return report
    applied = apply_query(store, step.doc)
    report.applied.append(applied)

    board = [Order.from_row(row) for row in store.order_board()]
    for fresh in [o for o in board if o.finished]:
        pause = reward_wait_seconds(fresh)
        if pause:
            report.notes.append(f"领奖 {fresh.order_id} 前再等 {pause:.1f} 秒（交单后满 "
                                f"{REWARD_MIN_MS / 1000:g} 秒才领）")
            sleep(pause)
        step = perform("reward", order_id=fresh.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            continue
        applied = apply_reward(store, step.doc, order=fresh, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.ok:
            report.rewarded.append(fresh.order_id)
        sleep(max(0.0, float(delay)))
    return report


def refuse_orders(store, order_ids: list[int], *, send: bool = False, sender=None,
                  token: str | None = None, fv: str | None = None,
                  timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
                  delay: float = DEFAULT_DELAY, sleep=time.sleep, sink=None) -> RoundReport:
    """删除订单（服务端会把这个槽位换成新单）。"""
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：删单后无法回写")
        return report
    board = {int(row["order_id"]): Order.from_row(row) for row in store.order_board()}
    for order_id in order_ids:
        order = board.get(int(order_id))
        if order is None:
            report.errors.append(f"订单 {order_id} 不在板上（先 --refresh 或核对 order_id）")
            continue
        if order.finished:
            report.errors.append(f"订单 {order_id} 已经完成了 —— 该领奖，删掉就白干了")
            continue
        report.refused.append(order.order_id)
        if not send:
            report.steps.append(Step(kind="refuse",
                                     batch=plan_batch("refuse", order_id=order.order_id,
                                                      token=token, fv=fv)))
            continue
        step = perform("refuse", order_id=order.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            continue
        applied = apply_refuse(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
        sleep(max(0.0, float(delay)))
    return report


def submit_orders(store, order_ids: list[int], **kwargs) -> RoundReport:
    """只提交指定的单（不自动挑），走与 `run_round` 一样的校验与回写。"""
    send = bool(kwargs.pop("send", False))
    sender = kwargs.pop("sender", None)
    token = kwargs.pop("token", None)
    fv = kwargs.pop("fv", None)
    timeout = kwargs.pop("timeout", DEFAULT_TIMEOUT)
    use_proxy = kwargs.pop("use_proxy", False)
    delay = float(kwargs.pop("delay", DEFAULT_DELAY))
    wait = float(kwargs.pop("wait", DEFAULT_WAIT))
    sleep = kwargs.pop("sleep", time.sleep)
    sink = kwargs.pop("sink", None)
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：提交后无法回写")
        return report
    board = {int(row["order_id"]): Order.from_row(row) for row in store.order_board()}
    stock = stock_map(store)
    virtual = dict(stock)
    for order_id in order_ids:
        order = board.get(int(order_id))
        if order is None:
            report.errors.append(f"订单 {order_id} 不在板上（先 --refresh 或核对 order_id）")
            continue
        code, why = check_order(order, virtual)
        if code != "submit":
            report.errors.append(f"订单 {order_id} 现在不能交：{why}")
            continue
        for item_id, need in order.demand().items():
            virtual[item_id] = int(virtual.get(item_id) or 0) - need
        report.submitted.append(order.order_id)
        if not send:
            report.steps.append(Step(kind="accomplish",
                                     batch=plan_batch("accomplish", order_id=order.order_id,
                                                      token=token, fv=fv)))
            continue
        step = perform("accomplish", order_id=order.order_id, token=token, fv=fv,
                       timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            return report
        applied = apply_submit(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
            return report
        sleep(max(0.0, delay))

    if send and report.submitted:
        sleep(max(0.0, wait))
        step = perform("query", token=token, fv=fv, timeout=timeout, use_proxy=use_proxy,
                       sender=sender, sink=sink)
        report.steps.append(step)
        if not step.error:
            report.applied.append(apply_query(store, step.doc))
            board = [Order.from_row(row) for row in store.order_board()]
            for order in [o for o in board if o.finished]:
                pause = reward_wait_seconds(order)
                if pause:
                    report.notes.append(f"领奖 {order.order_id} 前再等 {pause:.1f} 秒"
                                        f"（交单后满 {REWARD_MIN_MS / 1000:g} 秒才领）")
                    sleep(pause)
                step = perform("reward", order_id=order.order_id, token=token, fv=fv,
                               timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
                report.steps.append(step)
                if step.error:
                    report.errors.append(step.error)
                    continue
                applied = apply_reward(store, step.doc, order=order, request_ts=step.batch.ts)
                report.applied.append(applied)
                if applied.ok:
                    report.rewarded.append(order.order_id)
                sleep(max(0.0, delay))
    return report


def reward_orders(store, order_ids: list[int], *, send: bool = False, sender=None,
                  token: str | None = None, fv: str | None = None,
                  timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
                  delay: float = DEFAULT_DELAY, sleep=time.sleep,
                  sink=None) -> RoundReport:
    """只领指定订单的奖。"""
    report = RoundReport(dry_run=not send)
    if store is None:
        report.errors.append("没有可用数据库（--no-db）：领奖后无法回写")
        return report
    board = {int(row["order_id"]): Order.from_row(row) for row in store.order_board()}
    for order_id in order_ids:
        order = board.get(int(order_id))
        if order is None:
            report.errors.append(f"订单 {order_id} 不在板上（先 --refresh 或核对 order_id）")
            continue
        if not order.finished and not order.stale_submit:
            report.errors.append(f"订单 {order_id} 还没完成（status={order.status}）—— "
                                 "先提交，或等几秒再领取")
            continue
        report.rewarded.append(order.order_id)
        if not send:
            report.steps.append(Step(kind="reward",
                                     batch=plan_batch("reward", order_id=order.order_id,
                                                      token=token, fv=fv)))
            continue
        pause = reward_wait_seconds(order)
        if pause:
            report.notes.append(f"领奖 {order.order_id} 前再等 {pause:.1f} 秒"
                                f"（交单后满 {REWARD_MIN_MS / 1000:g} 秒才领）")
            sleep(pause)
        step = perform("reward", order_id=order.order_id, token=token, fv=fv, timeout=timeout,
                       use_proxy=use_proxy, sender=sender, sink=sink)
        report.steps.append(step)
        if step.error:
            report.errors.append(step.error)
            continue
        applied = apply_reward(store, step.doc, order=order, request_ts=step.batch.ts)
        report.applied.append(applied)
        if applied.errors:
            report.errors += applied.errors
        sleep(max(0.0, delay))
    return report


# ============================================================================
# 八、读库：概览 / 命令行
# ============================================================================

def open_store(db_path: Path, *, no_db: bool = False):
    if no_db:
        return None
    import lover_db

    return lover_db.Store(db_path)


def ensure_board(store) -> str:
    """保证订单板有数据：板子空 / 快照更新时，按**当前快照**的 msg 15 对齐一次（不发包）。

    panorama 本来就带订单板，所以「打开看板就想看到订单」不该额外发一次 `order/query`。
    `submitted`/`submit_ms` 这类本地标记由 `sync_order_board` 保留，不会被盖掉。
    """
    if store is None:
        return ""
    result = store.sync_order_board_from_snapshot()
    if result.get("skipped"):
        return ""
    return (f"订单板已按当前快照对齐：共 {result.get('total', 0)} 单"
            f"（新增 {result.get('added', 0)}、移除 {result.get('removed', 0)}）")


def print_overview(store, *, now_ms: int | None = None) -> int:
    """只读概览：订单板 + 每单能干什么 + 缺什么 + 已领多少。"""
    if store is None:
        print("（--no-db：没有数据库，读不到订单板）")
        return 2
    seeded = ensure_board(store)
    board = [Order.from_row(row) for row in store.order_board()]
    stamp = store.order_board_stamp()
    if seeded:
        print(seeded)
    print(f"订单板：{len(board)} 单 ｜ 数据时刻 {fmt_ts(stamp) if stamp else '（还没取过）'}")
    if not board:
        print("  空 —— 先 `python order_lover.py --refresh` 取一份")
        return 0
    stock = stock_map(store)
    import store_policy as sp          # 局部导入：避免模块级循环（store_policy 也 import 本模块）
    inflight_map = sp.pending(store)   # 在产（份）：只用于「另有 N 在产」的提示
    codes: dict[str, int] = {}
    for order in sorted(board, key=lambda o: (o.slot, -o.status)):
        code, why = check_order(order, stock, now_ms=now_ms, pending=inflight_map)
        codes[code] = codes.get(code, 0) + 1
        flag = {"reward": "✓领奖", "submit": "→可交", "waiting": "·倒计时",
                "submitted": "·等完成", "short": "✗缺货"}.get(code, code)
        print(f"  {flag} {order.describe()}")
        print(f"        {why}")
    summary = store.order_summary()
    print()
    print("可执行：" + "、".join(f"{k} {v}" for k, v in sorted(codes.items())))
    earned = {row["kind"]: row for row in summary["by_kind"]}
    if earned:
        print("累计：" + "、".join(
            f"{KIND_LABELS.get(kind, kind)} {row['times']} 次"
            + (f"（金币 +{row['gold']}、经验 +{row['exp']}）" if row["gold"] or row["exp"] else "")
            for kind, row in earned.items()))
    return 0


def cmd_apply_response(store, path: Path, *, force: bool = False) -> int:
    """离线补账：拿一份落盘的响应回写（按消息类型判断是 query/提交/领奖/删除）。"""
    import lover_db

    doc, meta = lover_db.read_report(path)
    if not isinstance(doc, dict):
        print(f"✗ {path.name} 不是 JSON 响应")
        return 2
    order = None
    orders, _count, _op, types = parse_orders(doc)
    if MSG_ORDER_INFO in types:
        report = apply_query(store, doc)
    elif MSG_ORDER_REWARD in types:
        order_id = order_ids_from_name(path) or (orders[0].order_id if orders else None)
        report = apply_reward(store, doc, order_id=order_id)
    elif MSG_ORDER_REFUSE in types:
        order_id = order_ids_from_name(path)
        report = apply_refuse(store, doc, order_id=order_id)
    elif MSG_ORDER_NEXT in types or parse_costs(doc):
        order_id = order_ids_from_name(path)
        report = apply_submit(store, doc, order_id=order_id)
    else:
        print(f"⚠ {path.name}：认不出这是哪种订单响应（消息类型 {types}），未回写")
        return 1
    if force and report.errors:
        print("（--force 不支持绕过业务校验：订单回写必须自洽）")
    for line in report.lines():
        print(line)
    print("  " + report.summary())
    return 0 if report.ok else 1


def order_ids_from_name(path: Path) -> int | None:
    """从 `order-<kind>-<ts>-<order_id>.resp.txt` 里抠出 order_id。"""
    stem = path.name
    for suffix in (".resp.txt", ".req.txt", ".txt"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    parts = stem.split("-")
    return _num(parts[-1]) if len(parts) >= 2 else None


def selftest() -> int:
    """离线自检（临时库 + patch 掉网络层），**不发任何请求**。"""
    import tempfile

    import lover_db

    total = 0
    failed = 0

    def check(desc: str, ok: bool, detail: str = "") -> None:
        nonlocal total, failed
        total += 1
        if ok:
            print(f"✓ {desc}" + (f" ｜ {detail}" if detail else ""))
        else:
            failed += 1
            print(f"✗ {desc}" + (f" ｜ {detail}" if detail else ""))

    TOKEN = "<ACCESS_TOKEN>"
    HERE_TMP = Path(tempfile.mkdtemp(prefix="order-selftest-"))

    # ---- 1) 五条真实抓包的签名逐位回放 ----
    cases = [
        ("#22559 query", "query", None, 1792204397483, "e27c7f7913d07e29ad7cf6460c37ad22"),
        ("#22562 accomplish", "accomplish", 2804851606, 1792204405180,
         "423ec5184962f8f1df5162dbeebbfc3f"),
        ("#22606 query", "query", None, 1792204424077, "499cac18d3b9945482ad21f1fb7e6b9f"),
        ("#22607 reward", "reward", 2804851606, 1792204424170,
         "8c317bd398952d262e7df685f2cb4373"),
        ("#22625 refuse", "refuse", 2804851876, 1792204708839,
         "bb4866136f0702e09ca860e135ea157e"),
    ]
    for name, kind, order_id, ts, expect in cases:
        if kind == "accomplish":
            batch = plan_batch(kind, order_id=order_id, by_rainbow_coin=0, token=TOKEN, fv="3091", ts=ts)
        elif order_id:
            batch = plan_batch(kind, order_id=order_id, token=TOKEN, fv="3091", ts=ts)
        else:
            batch = plan_batch(kind, token=TOKEN, fv="3091", ts=ts)
        got = batch.body.rsplit("sig=", 1)[-1].strip()
        check(f"{name}：签名逐位复现", got == expect, f"{got} vs {expect}")

    # ---- 2) 订单解析（query 响应）----
    query_doc = {"result": 1, "messages": [
        {"op_time": 1792204399170, "msg_type": 15, "orders": [
            {"order_id": 2804851606, "slot": 2, "buyer": 2, "coin": 24, "exp": 17,
             "status": 0, "time_left": -1, "descId": 8, "icon": 3, "special": 0,
             "exp_bonus": 0, "gold_bonus": 0,
             "items": [{"item_id": 202001, "count": 1}, {"item_id": 201005, "count": 4}]},
            {"order_id": 2804851876, "slot": 5, "buyer": 2, "coin": 62, "exp": 16,
             "status": 0, "time_left": -1, "descId": 7,
             "items": [{"item_id": 201003, "count": 12}]},
        ]},
        {"orderCount": 0, "msg_type": 226, "op_time": 1792204399171, "boxList": []},
    ]}
    orders, order_count, op_time, types = parse_orders(query_doc)
    check("解析 #22559：解析出 2 单 + orderCount=0 + 消息类型 15/226",
          len(orders) == 2 and order_count == 0 and op_time == 1792204399171
          and types == [15, 226], f"{len(orders)}/{order_count}/{op_time}/{types}")
    first = orders[0]
    check("解析：字段（槽位/买家/金币/经验/descId/需求）都对",
          (first.slot, first.buyer, first.coin, first.exp, first.desc_id) == (2, 2, 24, 17, 8)
          and first.demand() == {202001: 1, 201005: 4}, first.describe())
    check("解析：total_items / density 可算（收益 41 / 5 份 = 8.2）",
          first.total_items == 5 and abs(first.density - 8.2) < 1e-9, str(first.density))

    submit_doc = {"result": 1, "messages": [
        {"exp_bonus": 0, "descId": 9, "icon": 4, "op_time": 1792204406586, "slot": 2,
         "buyer": 1, "special": 0, "time_left": 0, "msg_type": 47, "exp": 18,
         "gold_bonus": 0, "items": [{"item_id": 204001, "count": 1}],
         "order_id": 2809234216, "status": 0, "coin": 45},
        {"warehouses": [{"items_cost": [{"item_id": 201005, "count": 4}], "category": 1},
                        {"items_cost": [{"item_id": 202001, "count": 1}], "category": 2}],
         "op_time": 1792204406586, "msg_type": 102, "farm_id": "985100000000001"},
        {"orderCount": 1, "msg_type": 226, "op_time": 1792204406586, "boxList": []},
    ]}
    new_orders, count2, _op2, types2 = parse_orders(submit_doc)
    costs = parse_costs(submit_doc)
    check("解析 #22562：msg 47 顶层订单被认出来（新单 2809234216）",
          len(new_orders) == 1 and new_orders[0].order_id == 2809234216 and count2 == 1,
          f"{[o.order_id for o in new_orders]}/{types2}")
    check("解析 #22562：msg 102 的实扣（小麦×4 + 鸡蛋×1，分类 1/2）",
          {(c["item_id"], c["count"], c["category"]) for c in costs}
          == {(201005, 4, 1), (202001, 1, 2)}, str(costs))

    reward_doc = {"result": 1, "messages": [
        {"op_time": 1792204425566, "msg_type": 45},
        {"exp_bonus": 4, "op_time": 1792204425566, "exp_inc": 17, "gold_inc": 24,
         "msg_type": 103, "gold_bonus": 3, "farm_id": "985100000000001"}]}
    income = parse_income(reward_doc)
    check("解析 #22607：收益（金币+24 / 经验+17 / 额外 +3 / +4）",
          income["gold_inc"] == 24 and income["exp_inc"] == 17
          and income["gold_bonus"] == 3 and income["exp_bonus"] == 4, str(income))

    refuse_doc = {"result": 1, "messages": [
        {"exp_bonus": 0, "descId": 8, "icon": 4, "op_time": 1792204710253, "slot": 5,
         "buyer": 4, "special": 0, "time_left": 359, "msg_type": 66, "exp": 28,
         "gold_bonus": 0, "items": [{"item_id": 202002, "count": 1},
                                    {"item_id": 201004, "count": 3}],
         "order_id": 2809234838, "status": 0, "coin": 34}]}
    refused_new, _c3, _o3, types3 = parse_orders(refuse_doc)
    check("解析 #22625：删除后同槽位新单（time_left=359 倒计时）",
          len(refused_new) == 1 and refused_new[0].order_id == 2809234838
          and refused_new[0].time_left == 359 and types3 == [66], str(types3))

    # ---- 3) 库存 / 判定 / 计划 ----
    with lover_db.Store(HERE_TMP / "order.sqlite3") as store:
        store.save_snapshot({"result": 1, "messages": [
            {"msg_type": 2, "gold_coin": 280, "level": 10, "crops_capacity": 75},
            {"msg_type": 3, "warehouses": [
                {"category": 1, "items": [{"item_id": 201005, "count": 10},
                                          {"item_id": 201003, "count": 3},
                                          {"item_id": 201004, "count": 9}]},
                {"category": 2, "items": [{"item_id": 202001, "count": 2},
                                          {"item_id": 202002, "count": 0}]}]},
        ]}, {"taken_ms": 1792204400000}, source="selftest", kind="selftest")
        stock = stock_map(store)
        check("库存：跨 category 求和（201005 在 category 1 有 10 份）",
              stock.get(201005) == 10 and stock.get(202001) == 2, str(sorted(stock.items())))

        ok_order = Order(order_id=1, slot=1, coin=24, exp=17,
                         items=[{"item_id": 201005, "count": 10}])
        check("判定：货够 → submit", check_order(ok_order, stock)[0] == "submit",
              check_order(ok_order, stock)[1])
        gap_order = Order(order_id=2, slot=2, coin=50, exp=30,
                          items=[{"item_id": 201005, "count": 11}])
        code, why = check_order(gap_order, stock)
        check("判定：差 1 份 → short，且说清「差多少」",
              code == "short" and "差 1" in why, why)
        waiting = Order(order_id=3, slot=3, items=[{"item_id": 201005, "count": 1}],
                        time_left=120)
        check("判定：倒计时中 → waiting（交不了）",
              check_order(waiting, stock)[0] == "waiting", check_order(waiting, stock)[1])
        done = Order(order_id=4, slot=4, status=STATUS_DONE)
        check("判定：status=1 → reward", check_order(done, stock)[0] == "reward")
        stale = Order(order_id=5, slot=5, submitted=1, submit_ms=1792204400000,
                      items=[{"item_id": 201005, "count": 1}])
        code5, why5 = check_order(stale, stock, now_ms=1792204412000)
        check("判定：提交过但还没完成 → 绝不能重复提交（还要说等了多久）",
              code5 == "submitted" and "已提交 12 秒" in why5, why5)

        # 库存模拟：两单都要 10 份小麦，库存只有 10 —— 只能挑一单
        two = [Order(order_id=11, slot=1, coin=30, exp=10,
                     items=[{"item_id": 201005, "count": 10}]),
               Order(order_id=12, slot=2, coin=60, exp=20,
                     items=[{"item_id": 201005, "count": 10}])]
        picks, notes = plan_submit(two, stock, max_orders=5)
        check("计划：库存模拟（两单抢同一批货 → 只排收益高的那单）",
              len(picks) == 1 and picks[0].order_id == 12, str([p.order_id for p in picks]))
        check("计划：被挤掉的单有说明", any("吃掉了" in n for n in notes), str(notes)[:120])
        picks_density, _ = plan_submit(
            [Order(order_id=21, slot=1, coin=30, exp=10,
                   items=[{"item_id": 201005, "count": 10}]),          # 40/10 = 4
             Order(order_id=22, slot=2, coin=20, exp=20,
                   items=[{"item_id": 201003, "count": 3}])],           # 40/3 = 13.3
            {**stock, 201005: 99}, max_orders=2)
        check("计划：默认按收益密度排序（每份货换到的金币+经验）",
              [p.order_id for p in picks_density] == [22, 21],
              str([(p.order_id, round(p.density, 1)) for p in picks_density]))
        limited, notes2 = plan_submit(
            [Order(order_id=31, slot=i, coin=10, exp=10,
                   items=[{"item_id": 201005, "count": 1}]) for i in range(1, 6)],
            {**stock, 201005: 99}, max_orders=2)
        check("计划：单轮上限生效", len(limited) == 2 and any("上限" in n for n in notes2),
              f"{len(limited)}/{notes2}")

        # ---- 4) 回写：query 对齐 ----
        report = apply_query(store, query_doc, at_ms=1792204400000)
        board = store.order_board()
        check("回写 query：板上 2 单（槽 2 / 槽 5）",
              report.ok and len(board) == 2
              and [row["slot"] for row in board] == [2, 5], str(len(board)))
        check("回写 query：记录「最近取订单时刻」（本地闸门依据）",
              query_too_soon(store, now_ms=1792204400000 + 1000) == 2000,
              str(query_too_soon(store, now_ms=1792204400000 + 1000)))
        check("回写 query：闸门 3 秒之后放行",
              query_too_soon(store, now_ms=1792204400000 + 4000) == 0)

        # ---- 5) 回写：提交（扣货 + 新单入板 + 提交标记 + 流水）----
        target = next(o for o in map(Order.from_row, store.order_board())
                      if o.order_id == 2804851606)
        applied = apply_submit(store, submit_doc, order=target)
        check("回写提交：成功且记了流水", applied.ok and applied.log_ids, applied.summary())
        check("回写提交：新单 2809234216 入板（同槽位，板上有 3 单）",
              2809234216 in applied.new_orders and len(store.order_board()) == 3,
              str([row["order_id"] for row in store.order_board()]))
        after_cost = {row["item_id"]: int(row["count"]) for row in
                      store.table_rows("farm_warehouse_item")}
        check("回写提交：按响应 items_cost 扣货（小麦 10→6、鸡蛋 2→1）",
              after_cost.get(201005) == 6 and after_cost.get(202001) == 1, str(after_cost))
        marked = next(row for row in store.order_board() if row["order_id"] == 2804851606)
        check("回写提交：原单标了「已提交 + 提交时刻」（防重复提交的唯一凭据）",
              int(marked["submitted"]) == 1 and int(marked["submit_ms"]) == 1792204406586,
              str({k: marked[k] for k in ("order_id", "submitted", "submit_ms")}))
        again = next(o for o in map(Order.from_row, store.order_board())
                     if o.order_id == 2804851606)
        check("回写提交：这单现在判为 submitted（不会再排进提交清单）",
              check_order(again, stock_map(store))[0] == "submitted",
              check_order(again, stock_map(store))[1])

        # ---- 6) 回写：领奖（出板 + 金币入账 + 流水幂等）----
        done_order = next(o for o in map(Order.from_row, store.order_board())
                          if o.order_id == 2804851606)
        reward = apply_reward(store, reward_doc, order=done_order)
        check("回写领奖：成功、出板、金币 280 → 304",
              reward.ok and reward.gold_before == 280 and reward.gold_after == 304
              and not any(row["order_id"] == 2804851606 for row in store.order_board()),
              f"{reward.gold_before}→{reward.gold_after}")
        check("回写领奖：流水记下收益（金币+24 / 经验+17 / 加成 +3/+4）",
              reward.income["gold_inc"] == 24 and reward.income["exp_inc"] == 17,
              str(reward.income))
        dup = apply_reward(store, reward_doc, order=done_order)
        check("回写领奖：同一份响应再补一次不会多记流水（幂等键）",
              dup.ok and not dup.applied
              and len(store.order_log(limit=50, kind="reward")) == 1,
              f"applied={dup.applied} 流水={len(store.order_log(limit=50, kind='reward'))}")
        check("回写领奖：重复补账也**不会把金币加两遍**（280 + 24 = 304 恒定）",
              store.scalar_owner("gold_coin") is not None
              and int(store.scalar_owner("gold_coin")[1]) == 304,
              str(store.scalar_owner("gold_coin")))
        dup_submit = apply_submit(store, submit_doc, order=target)
        check("回写提交：重复补账也不会**再扣一遍货**（小麦仍是 6）",
              dup_submit.ok and not dup_submit.applied
              and {row["item_id"]: int(row["count"]) for row in
                   store.table_rows("farm_warehouse_item")}.get(201005) == 6,
              str(dup_submit.notes)[:100])

        # ---- 7) 回写：删除（换单）----
        before_refuse = [row["order_id"] for row in store.order_board()]
        refused = apply_refuse(store, refuse_doc, order_id=2804851876)
        after_refuse = [row["order_id"] for row in store.order_board()]
        check("回写删除：原单出板 + 同槽位新单入板",
              refused.ok and 2804851876 not in after_refuse and 2809234838 in after_refuse
              and len(before_refuse) == len(after_refuse), str(after_refuse))
        check("回写删除：新单带倒计时（time_left=359）",
              next(row["time_left"] for row in store.order_board()
                   if row["order_id"] == 2809234838) == 359)
        check("回写删除：流水记一条 refuse",
              len(store.order_log(limit=20, kind="refuse")) == 1,
              str(len(store.order_log(limit=20, kind="refuse"))))

        # ---- 8) 一轮 dry-run：只算不发 ----
        store.mark_order(2809234216, submitted=0, submit_ms=None)
        store.sync_order_board([
            {"order_id": 5101, "slot": 1, "buyer": 1, "coin": 30, "exp": 10, "status": 0,
             "time_left": -1, "items": [{"item_id": 201005, "count": 2}]},
            {"order_id": 5102, "slot": 2, "buyer": 2, "coin": 20, "exp": 40, "status": 1,
             "time_left": -1, "items": [{"item_id": 201003, "count": 1}]},
        ], at_ms=1792204500000, source="selftest")
        store.set_meta(META_QUERY_AT, 0)          # 清掉本地闸门，让 dry-run 也把 query 摆出来
        dry = run_round(store, send=False, refresh=True, now_ms=1792204500000)
        check("一轮 dry-run：把 query + 领奖 + 提交都算出来但不发",
              dry.dry_run and len(dry.steps) >= 3
              and all(step.batch is not None for step in dry.steps)
              and [s.kind for s in dry.steps][:2] == ["query", "reward"],
              str([s.kind for s in dry.steps]))
        check("dry-run：状态标记 submit/refuse 都没真执行",
              sorted(dry.rewarded) == [5102] and sorted(dry.submitted) == [5101],
              f"{dry.rewarded}/{dry.submitted}")
        check("dry-run：请求里带着新 ts 与签名（可核对）",
              all("sig=" in step.batch.body for step in dry.steps),
              dry.steps[0].batch.body[:60])

        # ---- 9) 真跑一轮（假 sender：不发包，但走完整解析 + 回写）----
        # 一个**有状态**的假服务端：提交后把那单标成已完成、并往同槽位塞一张新单；
        # 领奖后把单从板上摘掉。这样才真的走完「取→提交→等→再取→领奖」。
        fake_state = {"orders": {
            5101: {"order_id": 5101, "slot": 1, "buyer": 1, "coin": 30, "exp": 10,
                   "status": 0, "time_left": -1, "descId": 1,
                   "items": [{"item_id": 201005, "count": 2}]},
            5102: {"order_id": 5102, "slot": 2, "buyer": 2, "coin": 20, "exp": 40,
                   "status": 1, "time_left": -1, "descId": 2,
                   "items": [{"item_id": 201003, "count": 1}]},
        }}
        fresh_ids = iter([5103, 5104, 5105])
        clock = {"ms": 1792204505000}

        def fake_sender(batch, timeout=0, use_proxy=False):
            """按 kind 返回与真实抓包同构的响应（不碰网络）。"""
            clock["ms"] += 1000
            now = clock["ms"]
            if batch.kind == "query":
                doc = {"result": 1, "messages": [
                    {"op_time": now, "msg_type": 15,
                     "orders": [dict(o) for o in fake_state["orders"].values()]},
                    {"orderCount": sum(1 for o in fake_state["orders"].values()
                                       if o["status"] == 1),
                     "msg_type": 226, "op_time": now},
                ]}
            elif batch.kind == "accomplish":
                order = fake_state["orders"].get(batch.order_id)
                costs = ([{**item} for item in order["items"]] if order else [])
                if order:
                    order["status"] = 1                     # 服务端把它标成「已完成待领奖」
                new_id = next(fresh_ids)
                fake_state["orders"][new_id] = {
                    "order_id": new_id, "slot": order["slot"] if order else 1, "buyer": 3,
                    "coin": 45, "exp": 18, "status": 0, "time_left": -1, "descId": 9,
                    "items": [{"item_id": 201003, "count": 1}]}
                doc = {"result": 1, "messages": [
                    {"op_time": now, "msg_type": 47, **fake_state["orders"][new_id]},
                    {"op_time": now, "msg_type": 102,
                     "warehouses": [{"category": 1, "items_cost": costs}]},
                ]}
            else:                                   # reward
                fake_state["orders"].pop(batch.order_id, None)
                doc = {"result": 1, "messages": [
                    {"op_time": now, "msg_type": 45},
                    {"op_time": now, "msg_type": 103, "gold_inc": 30,
                     "exp_inc": 10, "exp_bonus": 3, "gold_bonus": 3}]}
            text = json.dumps(doc)
            return ("POST fake", text, 200, text,
                    HERE_TMP / "fake.req.txt", HERE_TMP / "fake.resp.txt")

        store.set_meta(META_QUERY_AT, 0)
        ran = run_round(store, send=True, sender=fake_sender, refresh=True, wait=0,
                        delay=0, sleep=lambda _s: None, now_ms=1792204510000)
        check("真跑：先领已完成的 5102，再提交 5101，提交后那单完成又被领掉",
              ran.rewarded == [5102, 5101] and ran.submitted == [5101],
              f"领{ran.rewarded}/交{ran.submitted}")
        check("真跑：没有错误", not ran.errors, str(ran.errors))
        check("真跑：把「等完成后再取一次 → 领奖」也走到了（query 出现 2 次）",
              sum(1 for step in ran.steps if step.kind == "query") == 2,
              str([s.kind for s in ran.steps]))
        gold_now = store.scalar_owner("gold_coin")
        check("真跑：金币按两次领奖累加（304 + 30 + 30 = 364）",
              gold_now is not None and int(gold_now[1]) == 364, str(gold_now))
        board_after = [row["order_id"] for row in store.order_board()]
        check("真跑：领完的单都从板上摘掉（只剩服务端新塞的那张 5103）",
              board_after == [5103], str(board_after))
        check("真跑：流水里 submit / reward 都有",
              len(store.order_log(limit=50, kind="submit")) >= 1
              and len(store.order_log(limit=50, kind="reward")) >= 1,
              f"{len(store.order_log(limit=50, kind='submit'))}/"
              f"{len(store.order_log(limit=50, kind='reward'))}")

        # ---- 10) 删单的保护：已完成的单不许删 ----
        store.sync_order_board([
            {"order_id": 6101, "slot": 1, "coin": 10, "exp": 10, "status": 1,
             "items": [{"item_id": 201005, "count": 1}]},
            {"order_id": 6102, "slot": 2, "coin": 10, "exp": 10, "status": 0,
             "items": [{"item_id": 201005, "count": 1}]},
        ], at_ms=1792204600000, source="selftest")
        blocked = refuse_orders(store, [6101], send=False)
        check("删单：已完成（status=1）的单拒绝删除（该领奖而不是删掉）",
              blocked.errors and not blocked.refused, str(blocked.errors))
        allowed = refuse_orders(store, [6102], send=False)
        check("删单：待提交的单可以删（dry-run 只算请求）",
              allowed.refused == [6102] and allowed.steps[0].kind == "refuse"
              and "order_id=6102" in allowed.steps[0].batch.body,
              allowed.steps[0].batch.body[:80] if allowed.steps else "")

        # ---- 10.5) 自动一轮（dry-run）：三条规则删单 + 只提交一单 ----
        import store_policy as sp
        sp.seed_policies(store)
        sp.save_policy(store, 201005, min_count=0, max_count=20, auto_produce=True)
        store.sync_order_board([
            {"order_id": 7101, "slot": 1, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 201005, "count": 1}]},
            {"order_id": 7102, "slot": 2, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 204009, "count": 1}]},   # 0 库存 + 没开自动生产 → 该删
        ], at_ms=1792204600000, source="selftest")
        dry_auto = auto_round(store, send=False, refresh=False, now_ms=1792204605000,
                              sleep=lambda _s: None)
        check("自动一轮（dry-run）：零库存且不自动生产的单被删",
              dry_auto.refused == [7102], f"删{dry_auto.refused} {dry_auto.notes}")
        check("自动一轮（dry-run）：最多只交 DEFAULT_MAX_ORDERS 单（默认 3）",
              len(dry_auto.submitted) <= DEFAULT_MAX_ORDERS, str(dry_auto.submitted))
        check("自动一轮（dry-run）：请求里最多 DEFAULT_MAX_ORDERS 条 accomplish",
              sum(1 for step in dry_auto.steps if step.kind == "accomplish")
              <= DEFAULT_MAX_ORDERS,
              str([s.kind for s in dry_auto.steps]))
        check("自动一轮（dry-run）：删单理由写清楚了（零库存）",
              any("零库存" in note for note in dry_auto.notes), str(dry_auto.notes[:3]))

        # ---- 10.5b) 服务端回 20145「未到显示时间」的单：本地暂停尝试 ----
        block_refuse(store, 7102, now_ms=1792204605000)
        skipped_auto = auto_round(store, send=False, refresh=False, now_ms=1792204606000,
                                  sleep=lambda _s: None)
        check("被服务端回过 20145 的单不再反复试删除（本地黑名单 10 分钟）",
              7102 not in skipped_auto.refused
              and any("跳过" in note for note in skipped_auto.notes),
              f"删{skipped_auto.refused} {skipped_auto.notes[:2]}")
        check("业务码人话：20145 → 未到显示时间",
              "未到显示时间" in result_note(20145), result_note(20145))

        # ---- 10.5c) send 路径：refuse 真回 20145 → 记黑名单、不炸（这条曾因笔误炸过）----
        def refuse_20145_sender(batch, timeout=0, use_proxy=False):
            text = json.dumps({"result": REFUSE_NOT_VISIBLE, "error_msg": "订单未到显示时间"})
            return ("POST fake", text, 200, text,
                    HERE_TMP / "fake.req.txt", HERE_TMP / "fake.resp.txt")

        store.sync_order_board([
            {"order_id": 7201, "slot": 3, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 204009, "count": 1}]},
        ], at_ms=1792204600000, source="selftest")
        blocked_run = auto_round(store, send=True, sender=refuse_20145_sender, refresh=False,
                                 now_ms=1792204700000, sleep=lambda _s: None)
        check("send 路径：refuse 回 20145 → 不炸，说明里写明本地暂停 10 分钟",
              any("未到显示时间" in note for note in blocked_run.notes),
              f"错{blocked_run.errors} 记{blocked_run.notes[:2]}")
        check("send 路径：20145 的单落进本地黑名单（下一轮不再发 refuse）",
              7201 in refuse_blocked(store), str(refuse_blocked(store)))
        # ★ 20145 是「这一单删不了」，**不是这一轮失败**：塞进 errors 会让整轮判 failed
        #   → 退避 120s×2^n（最长 10 分钟）→ 可提交的单被一条删不掉的单拖住。
        #   2026-10-25 两天日志实测：订单通道 110 次失败里 109 次是它。
        check("20145 不算整轮失败（不计失败连击、不退避）",
              not blocked_run.errors, str(blocked_run.errors))

        # ---- 10.5c-2) 回归钉（2026-11-19）：第二遍「换新单」删单**必须也看黑名单** ----
        # 修之前：第一遍按黑名单过滤了，但第二遍是直接读 `order_board()` 的 ——
        # 上一轮被判 20145 的单不在 `touched` 里，于是每轮都被重新判成「该删」→
        # 再发一次 refuse → 再吃 20145 → 再拉黑 10 分钟，永远出不来。
        # 594 号两天里 20145 累计 3022 次，就是这个循环刷出来的。
        refuse_calls: list[int] = []

        def mixed_refuse_sender(batch, timeout=0, use_proxy=False):
            """7401 回 20145（删不掉），7402 正常受理。"""
            if batch.kind == "refuse":
                refuse_calls.append(batch.order_id)
                if batch.order_id == 7401:
                    text = json.dumps({"result": REFUSE_NOT_VISIBLE,
                                       "error_msg": "订单未到显示时间"})
                else:
                    text = json.dumps({"result": 1, "messages": [
                        {"msg_type": 66, "op_time": int(time.time() * 1000)}]})
            else:
                text = json.dumps({"result": 1, "messages": [
                    {"op_time": int(time.time() * 1000), "msg_type": 15, "orders": []},
                    {"orderCount": 0, "msg_type": 226,
                     "op_time": int(time.time() * 1000)}]})
            return ("POST fake", text, 200, text,
                    HERE_TMP / "fake.req.txt", HERE_TMP / "fake.resp.txt")

        base_ms = int(time.time() * 1000)
        store.sync_order_board([
            {"order_id": 7401, "slot": 1, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 204009, "count": 1}]},     # 零库存 + 没策略 → 该删
            {"order_id": 7402, "slot": 2, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 204009, "count": 1}]},
        ], at_ms=base_ms, source="selftest")
        store.set_meta(META_QUERY_AT, 0)
        first = auto_round(store, send=True, sender=mixed_refuse_sender, refresh=False,
                           now_ms=base_ms + 1000, sleep=lambda _s: None)
        check("第一遍：删得掉的删掉、删不掉的落黑名单（7401 判 20145）",
              refuse_calls.count(7401) == 1 and refuse_calls.count(7402) == 1,
              f"refuse 调用 {refuse_calls}｜记{first.notes[:3]}")
        # 第二轮：7401 还在板上、还在黑名单里 → 一遍都不许再发 refuse
        refuse_calls.clear()
        store.set_meta(META_QUERY_AT, 0)
        second = auto_round(store, send=True, sender=mixed_refuse_sender, refresh=False,
                            now_ms=base_ms + 2000, sleep=lambda _s: None)
        check("**回归（2026-11-19）**：黑名单里的单在第二遍「换新单」里也不再试删"
              "（原来每轮必撞一次 20145，594 号两天 3022 次）",
              not refuse_calls, f"又发了 {refuse_calls}｜记{second.notes[:3]}")
        check("回归：第二遍确实跑了（说明这条路径还活着，不是被整体跳过）",
              any("跳过" in note and "未到显示时间" in note for note in second.notes),
              str(second.notes[:3]))
        check("删单额度只数**真删掉的**（20145 与失败不占本轮额度）",
              first.refused[:2] == [7401, 7402] or set(first.refused) == {7401, 7402},
              f"refused={first.refused}")

        # ---- 10.5d) 一轮多单（2026-10-25）：3 单可交 → 一轮全交掉 ----
        # 背景：只交一单时，板子上 5 单可交要排队 45 秒 × 4 = 3 分钟，
        # 用户看到的就是「有可提交的订单却不执行」。
        def batch_sender(batch, timeout=0, use_proxy=False):
            now = int(time.time() * 1000)
            if batch.kind == "accomplish":
                doc = {"result": 1, "messages": [
                    {"op_time": now, "msg_type": 47, "order_id": batch.order_id,
                     "slot": 1, "status": 1, "items": []},
                    {"op_time": now, "msg_type": 102, "warehouses": []}]}
            else:
                doc = {"result": 1, "messages": [
                    {"op_time": now, "msg_type": 15, "orders": []},
                    {"op_time": now, "msg_type": 226, "orderCount": 0}]}
            text = json.dumps(doc)
            return ("POST fake", text, 200, text,
                    HERE_TMP / "fake.req.txt", HERE_TMP / "fake.resp.txt")

        store.sync_order_board([
            {"order_id": 7301, "slot": 1, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 201003, "count": 1}]},
            {"order_id": 7302, "slot": 2, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 201003, "count": 1}]},
            {"order_id": 7303, "slot": 3, "coin": 30, "exp": 10, "status": 0,
             "items": [{"item_id": 201003, "count": 1}]},
        ], at_ms=int(time.time() * 1000), source="selftest")
        store.set_meta(META_QUERY_AT, 0)
        multi = auto_round(store, send=True, sender=batch_sender, refresh=False,
                           auto_delete=False, auto_produce=False,
                           wait=0, delay=0, sleep=lambda _s: None)
        check("一轮多单：3 单货齐 → 一轮就交 3 单（不再一单等一轮）",
              len(multi.submitted) == 3 and not multi.errors,
              f"交{multi.submitted} 错{multi.errors}")
        check("一轮多单：3 条 accomplish 各带自己的 order_id",
              [s.batch.order_id for s in multi.steps if s.kind == "accomplish"]
              == multi.submitted,
              str([s.batch.order_id for s in multi.steps if s.kind == "accomplish"]))
        # 提交后只查一次、领奖一次（多单摊薄了查询开销，不是每单重来一遍）
        check("一轮多单：查单只多发 1 次（提交后统一查一次再领奖）",
              sum(1 for s in multi.steps if s.kind == "query") == 1,
              str([s.kind for s in multi.steps]))

        # ---- 10.6) 领奖节奏：交单后必须满 10 秒才发 reward ----
        now_real = int(time.time() * 1000)
        store.sync_order_board([
            {"order_id": 8101, "slot": 1, "coin": 10, "exp": 5, "status": 1,
             "items": [{"item_id": 201005, "count": 1}]},
        ], at_ms=now_real, source="selftest")
        store.mark_order(8101, submitted=1, submit_ms=now_real - 2000)
        slept: list[float] = []
        paced = reward_orders(store, [8101], send=True, sender=fake_sender,
                              sleep=lambda seconds: slept.append(seconds))
        check("领奖节奏：交单才 2 秒 → 发 reward 前先补等约 8 秒",
              any(7.0 <= seconds <= 9.0 for seconds in slept), str(slept))
        check("领奖节奏：等够之后照样领到", paced.rewarded == [8101], str(paced.errors))
        check("领奖节奏：说明里写清了为什么等",
              any("再等" in note for note in paced.notes), str(paced.notes))

        # ---- 10.6b) 收货/排产优先级：订单最缺的货排前面（2026-10-19）----
        store.sync_order_board([
            {"order_id": 8201, "slot": 1, "coin": 10, "exp": 10, "status": 0,
             "items": [{"item_id": 201005, "count": 50}]},        # 缺口远大于 2
            {"order_id": 8202, "slot": 2, "coin": 10, "exp": 10, "status": 0,
             "items": [{"item_id": 204009, "count": 2}]},         # 库存 0 → 缺 2
            {"order_id": 8203, "slot": 3, "coin": 10, "exp": 10, "status": 1,
             "items": [{"item_id": 203001, "count": 99}]},        # 已完成 → 不算需求
        ], at_ms=1792204600000, source="selftest")
        pri = priority_items(store)
        check("priority_items：缺口大的排前面（小麦 → 牛奶）",
              pri[:2] == [201005, 204009], str(pri))
        check("priority_items：已完成的单不算需求（203001 不在清单里）",
              203001 not in pri, str(pri))
        check("priority_items：同一物品只出现一次", len(pri) == len(set(pri)), str(pri))

    # ---- 10.7) 领奖节奏的纯函数口径（不依赖 sleep）----
    now_ref = 1792204600000
    check("领奖节奏：交单 3 秒后还差 7 秒",
          abs(reward_wait_seconds(
              Order(order_id=1, slot=1, submitted=1, submit_ms=now_ref - 3000,
                    status=STATUS_DONE), now_ms=now_ref) - 7.0) < 0.01,
          str(reward_wait_seconds(
              Order(order_id=1, slot=1, submitted=1, submit_ms=now_ref - 3000,
                    status=STATUS_DONE), now_ms=now_ref)))
    check("领奖节奏：交单 30 秒后不再等",
          reward_wait_seconds(
              Order(order_id=2, slot=2, submitted=1, submit_ms=now_ref - 30000,
                    status=STATUS_DONE), now_ms=now_ref) == 0)
    check("领奖节奏：没记过 submit_ms（游戏里交的单）不拦",
          reward_wait_seconds(Order(order_id=3, slot=3, status=STATUS_DONE),
                              now_ms=now_ref) == 0)

    # ---- 11) 文件命名与 order_id 反解（补账要靠它）----
    check("落盘文件名能反解出 order_id",
          order_ids_from_name(Path("order-accomplish-1792204405180-2804851606.resp.txt"))
          == 2804851606
          and order_ids_from_name(Path("order-query-1792204424077-0.resp.txt")) == 0,
          "ok")
    check("业务码人话：30002 → 订单不存在", "订单不存在" in result_note(30002), result_note(30002))

    # ---- 订单板每日奖励（2026-10-31）：解析 / 三态 / body 逐字 / 文案 ----
    # 夹具就是用户抓包里那份 msg 226（orderCount=44，两档 getStatus=2）。
    daily_doc = {"result": 1, "messages": [
        {"warehouses": [{"category": 2, "items_inc": [{"item_id": 904002, "count": 1}]}],
         "msg_type": 102, "op_time": 1793347128271},
        {"boxList": [{"itemId": 904002, "excavateRandomItems": [], "boxIndex": 10,
                      "expInc": 3420, "randomItemId": 0, "getStatus": 2,
                      "randomItemCount": 0, "itemCount": 1},
                     {"itemId": 904002,
                      "excavateRandomItems": [{"quantity": 2, "item_id": 913001},
                                              {"quantity": 1, "item_id": 913003},
                                              {"quantity": 2, "item_id": 913002}],
                      "boxIndex": 20, "expInc": 0, "randomItemId": 921001,
                      "getStatus": 2, "randomItemCount": 1, "itemCount": 1}],
         "boxIndex": 20, "boxCount": 587, "orderCount": 44,
         "op_time": 1793347128271, "msg_type": 226}]}
    parsed = parse_boxes(daily_doc)
    check("parse_boxes：orderCount=44、两档（10/20）都解析出来",
          parsed["seen"] and parsed["order_count"] == 44
          and [b.box_index for b in parsed["boxes"]] == [10, 20],
          f'{parsed["order_count"]} / {[b.box_index for b in parsed["boxes"]]}')
    check("parse_boxes：20 档的随机奖励与 excavateRandomItems 都认（不丢字段）",
          parsed["boxes"][1].random_item_id == 921001
          and len(parsed["boxes"][1].extra_items) == 3
          and parsed["boxes"][1].extra_items[0] == {"item_id": 913001, "count": 2},
          str(parsed["boxes"][1].extra_items))
    check("parse_gains：msg 102 的 items_inc 能拿到手物品",
          parse_gains(daily_doc) == [{"item_id": 904002, "count": 1, "category": 2}],
          str(parse_gains(daily_doc)))
    ready_box = Box(box_index=10, get_status=BOX_READY, item_id=904002, item_count=1)
    locked_box = Box(box_index=10, get_status=BOX_LOCKED)
    check("box_state：getStatus=1 才 ready；=2 已领；=0 且单数不够 locked",
          box_state(ready_box, 9) == "ready" and box_state(ready_box, 44) == "ready"
          and box_state(Box(box_index=10, get_status=BOX_CLAIMED), 44) == "claimed"
          and box_state(locked_box, 9) == "locked",
          f"{box_state(ready_box, 9)}/{box_state(locked_box, 9)}")
    check("box_state：单数够了但 getStatus=0 → unknown（不替服务端做决定）",
          box_state(locked_box, 12) == "unknown", box_state(locked_box, 12))
    check("ready_boxes：只挑 getStatus=1 的档（10、20 都够时两条都挑）",
          ready_boxes([ready_box, Box(box_index=20, get_status=BOX_READY)], 44) == [10, 20]
          and ready_boxes([locked_box, Box(box_index=20, get_status=BOX_CLAIMED)], 44) == [],
          "ok")
    box_batch = plan_batch("box", box_index=10, token=TOKEN, fv="3091", ts=1793454641394)
    check("boxreward 的 body 是 `box_index=10&access_token=…&fv=…&ts=…&sig=…`（抓包逐字）",
          box_batch.body.startswith("box_index=10&access_token=")
          and "&fv=3091&" in box_batch.body and "&sig=" in box_batch.body
          and "order_id" not in box_batch.body,
          box_batch.body[:60])
    try:
        plan_batch("box", token=TOKEN)
        box_guard = False
    except ValueError:
        box_guard = True
    check("boxreward 必须给 box_index（不给就本地报错，不发半截请求）", box_guard, "")
    check("boxes_text：一句话说清「已完成 N 单 + 两档状态」",
          boxes_text([ready_box, Box(box_index=20, get_status=BOX_CLAIMED)], 44)
          == "已完成 44 单 ｜ 10 单档：可领取（904002 火车装箱票×1） ｜ 20 单档：已领取",
          boxes_text([ready_box, Box(box_index=20, get_status=BOX_CLAIMED)], 44))

    print()
    print(f"自检：{total - failed}/{total} 通过")
    return 0 if failed == 0 else 1


# ============================================================================
# 九、命令行
# ============================================================================

def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="恋人空间 —— 订单：取单 / 提交 / 等完成 / 领奖 / 删除（默认 dry-run，不发包）")
    parser.add_argument("--db", default=str(paths.DB_PATH),
                        help="SQLite 路径（默认 data/lover.sqlite3）")
    parser.add_argument("--no-db", action="store_true", help="不读数据库（只算请求，不回写）")
    parser.add_argument("--send", action="store_true", help="真的发（默认只打印）")
    parser.add_argument("--refresh", action="store_true", help="先发一次 order/query 取最新订单")
    parser.add_argument("--run", action="store_true", help="跑一轮完整流程（提交→等→领奖）")
    parser.add_argument("--submit", type=int, nargs="+", metavar="ORDER_ID", help="只提交这些单")
    parser.add_argument("--reward", type=int, nargs="+", metavar="ORDER_ID", help="只领这些单的奖")
    parser.add_argument("--refuse", type=int, nargs="+", metavar="ORDER_ID", help="删除这些单")
    parser.add_argument("--box", type=int, nargs="*", default=None, metavar="BOX_INDEX",
                        help="领订单板每日奖励（10 / 20；不带档位 = 只领服务端说可领的）")
    parser.add_argument("--boxes", action="store_true",
                        help="领取所有可领的订单板每日奖励（同 --box 不带参数）")
    parser.add_argument("--apply-response", metavar="FILE", help="用落盘的响应离线补账")
    parser.add_argument("--wait", type=float, default=DEFAULT_WAIT,
                        help=f"提交后等几秒再查（默认 {DEFAULT_WAIT:g}；{CONFIG_HINT_WAIT}）")
    parser.add_argument("--max-orders", type=int, default=DEFAULT_MAX_ORDERS,
                        help=f"单轮最多提交几单（默认 {DEFAULT_MAX_ORDERS}）")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                        help=f"两条请求之间的间隔（默认 {DEFAULT_DELAY:g} 秒）")
    parser.add_argument("--sort", choices=("density", "coin", "exp", "slot"), default=DEFAULT_SORT,
                        help=f"提交顺序（默认 {DEFAULT_SORT}：每份货收益最高）")
    parser.add_argument("--watch", type=float, nargs="?", const=60.0, metavar="SEC",
                        help="常驻：每隔 SEC 秒跑一轮（隐含 --run --send，默认 60 秒）")
    parser.add_argument("--rounds", type=int, default=0, help="--watch 跑几轮（0 = 一直跑）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（给界面/脚本用）")
    parser.add_argument("--token", help="access_token（默认读环境变量/当前账号的 token）")
    parser.add_argument("--fv", help="fv 版本号")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--use-proxy", action="store_true", help="走系统代理（抓包时用）")
    parser.add_argument("--selftest", action="store_true", help="离线自检（临时库，不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = open_store(Path(args.db), no_db=args.no_db)
    try:
        if args.apply_response:
            return cmd_apply_response(store, Path(args.apply_response))

        common = dict(token=args.token, fv=args.fv, timeout=args.timeout,
                      use_proxy=args.use_proxy, send=bool(args.send))

        if args.refuse:
            report = refuse_orders(store, args.refuse, delay=args.delay, **common)
            for line in report.lines():
                print(line)
            print("  " + report.summary())
            return 0 if report.ok else 1

        if args.reward:
            report = reward_orders(store, args.reward, delay=args.delay, **common)
            for line in report.lines():
                print(line)
            print("  " + report.summary())
            return 0 if report.ok else 1

        if args.submit:
            report = submit_orders(store, args.submit, wait=args.wait, delay=args.delay, **common)
            for line in report.lines():
                print(line)
            print("  " + report.summary())
            return 0 if report.ok else 1

        if args.box is not None or args.boxes:
            report = claim_boxes(store, box_indexes=args.box or None, delay=args.delay, **common)
            for line in report.lines():
                print(line)
            print("  " + report.summary())
            return 0 if report.ok else 1

        if args.watch is not None:
            if not args.send:
                print("⚠ --watch 需要 --send（常驻就是要真跑）；这次按 dry-run 跑一轮看看")
            rounds = 0
            interval = max(5.0, float(args.watch))
            while True:
                rounds += 1
                print(f"\n===== 第 {rounds} 轮 {time.strftime('%H:%M:%S')} =====")
                report = run_round(store, refresh=True, wait=args.wait,
                                   max_orders=args.max_orders, delay=args.delay,
                                   sort=args.sort, **common)
                for line in report.lines():
                    print(line)
                print("  " + report.summary())
                if args.rounds and rounds >= args.rounds:
                    return 0 if report.ok else 1
                time.sleep(interval)

        if args.run or args.refresh:
            report = run_round(store, refresh=True, wait=args.wait,
                               max_orders=args.max_orders, delay=args.delay,
                               sort=args.sort, **common)
            if args.json:
                print(json.dumps({"dry_run": report.dry_run, "submitted": report.submitted,
                                  "rewarded": report.rewarded,
                                  "errors": report.errors,
                                  "steps": [{"kind": s.kind, "ok": s.ok,
                                             "error": s.error} for s in report.steps]},
                                 ensure_ascii=False, indent=2))
            else:
                for line in report.lines():
                    print(line)
                print("  " + report.summary())
            return 0 if report.ok else 1

        # 默认：只读概览
        return print_overview(store)
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
