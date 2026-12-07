#!/usr/bin/env python3
"""农场「鱼饵垂钓」—— 鱼饵工厂（105027）+ 熊猫垂钓大师（105026）合成的一条产线。

两条抓包（2026-10-29 用户提供，Reqable 原文，`ts` / `sig` 逐字节可复现）::

    POST /v1/game/farm/fishery/fish
    fishery_id=9219563271&seafood_id=207001&rainbow_coin=undefined&access_token=…&fv=3091&ts=…&sig=…
      → {"last_fish_time":1793268261713,"left_time":-1,"favor":0,"op_time":1793268387536,
         "msg_type":104,"fish_count":1}                      # 第 1 次：还能再钓
      → {"last_fish_time":1793268442214,"left_time":10772541,"favor":0,"op_time":1793268469673,
         "msg_type":104,"fish_count":2}                      # 第 2 次：等 ≈3 小时

    POST /v1/game/farm/factory/harvest                      # 收垂钓产物（就是这座「工厂」）
    factory_id=9219563271&product_ids=15825653959&rainbow_coin=0&rainbow_discount_item=undefined&…

字段口径（全部以服务端为准，**不猜**）
--------------------------------------
| 字段 | 含义 | 判据 |
|---|---|---|
| `left_time` | 距下一周期还有多久（**相对 ms**） | `-1`（或 `<=0`）= **现在可以垂钓**；`>0` = 周期冷却中 |
| `fish_count` | 本周期已经钓了几次 | 上限 **2**（用户口径「每两次垂钓后等 3 小时」） |
| `last_fish_time` | 上一次垂钓时刻（绝对 ms） | 只用于展示 |
| `op_time` | 这条状态的服务端时刻（绝对 ms） | 下一周期开始 = `op_time + left_time` |

⚠ `op_time + left_time` 的算法在抓包里对得上：`1793268469673 + 10772541 ≈ 1793279242214`，
正是「第 2 次垂钓后 3 小时」。所以**冷却到点时刻完全本地可算**，不需要轮询。

垂钓 = 一次「生产」
------------------
`fishery/fish` 就是这座建筑的「生产」动作（它不是普通工厂，`factory/produce` 对它无效）：
一条请求消耗 **1 份诱饵**、产 **1 件海鲜**，`time_produce = 10 秒`
（配置表 207001/207002/207003 都是 10 秒、`material` 各 1 份对应诱饵）。
10 秒后才完工，完工用**普通** `factory/harvest` 收（body 里的 `factory_id` 就是 `fishery_id`）。

所以一轮的固定顺序是::

    收已完工产物 → 垂钓 → 等 10 秒 → 收 → 垂钓 → 等 10 秒 → 收 → （鱼饵不够才排产）

为什么不能连钓两次再一起收：`熊猫垂钓大师` 的 `capacity_max = 1`（配置表），
一条产物占住唯一槽位，不收就排不进第二条 —— 抓包里两次垂钓之间也确实隔了收获。

诱饵 ↔ 海鲜（配置表 `material`，不写死）
----------------------------------------
    206001 鱼饵   → 207001 鱼肉
    206002 虾诱饵 → 207002 龙虾
    206003 鸭饲料 → 207003 小鸭羽毛
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog as catalog_mod  # noqa: E402
import credentials  # noqa: E402
import factory_lover as fl  # noqa: E402  （排产/收获的请求与回写都复用它，不另造一套）
import lover_api  # noqa: E402
import store_policy as sp  # noqa: E402  （库存 / 上下限策略的唯一口径）

# ============================================================================
# 一、常量
# ============================================================================

PATH_FISH = "/v1/game/farm/fishery/fish"
ENDPOINT_FISH = "fishery/fish"

#: 全景里的渔场段（`msg_type=104`）—— 进农场那一份响应里就有，**不额外查询**
MSG_FISHERY = 104

#: 建筑 id（配置表 `type=105`，但它们是**渔场**，不是普通工厂）
BUILDING_FISHERY = 105026      # 熊猫垂钓大师：垂钓 + 收海鲜
BUILDING_BAIT = 105027         # 鱼饵工厂：三种诱饵

BAITS: tuple[int, ...] = (206001, 206002, 206003)
SEAFOODS: tuple[int, ...] = (207001, 207002, 207003)
#: 这 6 件由「鱼饵垂钓」页专管 —— 谷仓 / 货仓的**库存监控清单与明细**不再列它们
#: （2026-10-29 用户要求：「对应物品监控也只显示在这个页面，从谷仓页面移除」）。
ALL_ITEMS: frozenset[int] = frozenset(BAITS) | frozenset(SEAFOODS)

#: 一个周期能垂钓几次（用户口径「垂钓是每次刷新可以进行两次」）
FISH_PER_CYCLE = 2
#: 一轮最多钓几次 —— 与周期上限同值，防止判据出错时把周期打爆
MAX_FISH_PER_ROUND = FISH_PER_CYCLE
#: 垂钓产物 10 秒完工（配置表 `time_produce`；这个常量只是「读不到配置时」的兜底）
FISH_SECONDS_FALLBACK = 10
#: 等收获时多留的余量（服务端 `left_time` 与客户端时钟总有几百毫秒差）
FISH_SETTLE_MARGIN_MS = 2_000
#: 周期兜底时长（用户口径「每两次垂钓后等 3 小时」）—— **只用于展示/兜底**，
#: 真正的到点时刻一律读服务端 `op_time + left_time`
CYCLE_FALLBACK_MS = 3 * 3600_000

#: 客户端把 `rainbow_coin` 原样发成字面量 `undefined`（和收获的
#: `rainbow_discount_item=undefined` 同一个套路）—— 照抄，签名才算得出同一个值
RAINBOW_UNDEFINED = "undefined"

#: 本地回写的落点：`meta['fishery.state']`。
#: 为什么不建表：`msg_type=104` 是**标量段**（不是数组），`raw_segment` 里已经完整存着它；
#: 建表还要同步归档 JSON，反而多一处可能不一致。这里只存「发包后服务端当场回的状态」，
#: 并记下它属于哪个快照 —— 新快照一进来（`snapshot_id` 变了）就地作废，不会盖住真相。
META_STATE = "fishery.state"

DEFAULT_TIMEOUT = 20.0
#: 两步之间的间隔（一拍一条，不背靠背）
DEFAULT_STEP_DELAY_MS = 1_200

#: 服务端结果码 → 人话（只收已知的；响应里有 `error_msg` 时优先用它）
RESULT_NOTES = {
    20003: "生产栏位已满（渔场只有一个槽位，产物没收走就排不进新的）",
    # 2026-10-29 实测（本号第 2 次垂钓后的冷却期发了一条）：这就是「周期没到」的码。
    # 原文只有一句「钓鱼大师太累了」，看不出是周期还是诱饵 —— 所以本地判据要自己先判，
    # 被这个码拒了说明本地那份周期过期了（或者周期确实没到）。
    20041: "钓鱼大师太累了（本周期钓满了 / 还没到下一周期 —— 本地判据是 "
           "`fish_count < 2` 且 `left_time <= 0`）",
    20046: "还不能垂钓（周期没到 / 诱饵不足）",
    20007: "仓库已满（收进不来）",
}

#: 测试用垫片：发送 / 睡眠 / 刷新（自检里换成假函数，**绝不真发包 / 绝不真等 10 秒**）
SENDER = None
SLEEPER = None
REFRESH = None


# ============================================================================
# 二、小工具
# ============================================================================


def _now_ms() -> int:
    return int(time.time() * 1000)


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _s(value: object) -> str:
    return "—" if value is None or value == "" else str(value)


def fmt_duration(ms: object) -> str:
    """毫秒 → 「1 时 23 分」（>1 天写「1 天 3 时」）。"""
    value = _int(ms) or 0
    if value <= 0:
        return "0 分"
    minutes = value // 60_000
    if minutes < 60:
        return f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 时 {minutes} 分"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 时"


def fmt_clock(ms: object) -> str:
    value = _int(ms) or 0
    if value <= 0:
        return "—"
    return datetime.fromtimestamp(value / 1000).strftime("%m-%d %H:%M")


def item_name(item_id: object) -> str:
    return catalog_mod.get_catalog().name(item_id) or ""


def item_label(item_id: object) -> str:
    name = item_name(item_id)
    return f"{name}（{item_id}）" if name else f"{item_id}"


def config_of(item_id: object) -> dict:
    entry = catalog_mod.get_catalog().entry(item_id) or {}
    raw = entry.get("raw_config")
    return raw if isinstance(raw, dict) else {}


def _sleep(ms: int) -> None:
    """等一会儿（自检里换成空函数，绝不真等）。"""
    if ms <= 0:
        return
    waiter = SLEEPER or time.sleep
    waiter(ms / 1000.0)


def _messages_of(doc: object) -> list[dict]:
    if isinstance(doc, list):
        return [one for one in doc if isinstance(one, dict)]
    if isinstance(doc, dict):
        messages = doc.get("messages")
        if isinstance(messages, list):
            return [one for one in messages if isinstance(one, dict)]
        return [doc] if "msg_type" in doc else []
    return []


# ============================================================================
# 三、诱饵 / 海鲜：配对关系全部来自配置表
# ============================================================================


def recipe_of(seafood_id: object) -> list[dict]:
    """这件海鲜的配方（`[{"id": 诱饵, "count": 1}]`）。"""
    try:
        return list(fl.product_config(seafood_id).get("material") or [])
    except Exception:  # noqa: BLE001
        return []


def bait_of(seafood_id: object) -> int | None:
    """这套要用哪种诱饵（配置表 `material[0].id`）。"""
    material = recipe_of(seafood_id)
    return _int(material[0].get("id")) if material else None


def bait_need(seafood_id: object) -> int:
    """一次垂钓要几份诱饵（配置表 `material[0].count`，实测三种都是 1）。"""
    material = recipe_of(seafood_id)
    return max(1, _int(material[0].get("count")) or 1) if material else 1


def seafood_of(bait_id: object) -> int | None:
    """反查：这种诱饵能钓什么（找不到 → None）。"""
    key = _int(bait_id)
    for seafood in SEAFOODS:
        if bait_of(seafood) == key:
            return seafood
    return None


def produce_seconds(item_id: object) -> int | None:
    """配置表里的生产时长（秒）：垂钓产物是 10，鱼饵是 5400 / 43200 / 16200。"""
    try:
        value = _int(fl.product_config(item_id).get("time_produce"))
    except Exception:  # noqa: BLE001
        value = None
    return value if value and value > 0 else None


def settle_ms(seafood_id: object = None) -> int:
    """「钓完等多久再收」= 产物时长 + 余量（读配置，读不到用 10 秒兜底）。"""
    seconds = produce_seconds(seafood_id) if seafood_id else None
    return (int(seconds or FISH_SECONDS_FALLBACK) * 1000) + FISH_SETTLE_MARGIN_MS


# ============================================================================
# 四、状态（`msg_type=104`）
# ============================================================================


def state(raw: dict | None) -> dict:
    """一段 104 → 归一化的状态字典（页面 / 判据 / 预演共用这一份）。"""
    src = raw if isinstance(raw, dict) else {}
    left = _int(src.get("left_time"))
    count = max(0, _int(src.get("fish_count")) or 0)
    op_time = _int(src.get("op_time"))
    last = _int(src.get("last_fish_time"))
    known = left is not None
    left_ms = max(0, left) if (left is not None and left > 0) else 0
    next_cycle = (op_time + left_ms) if (op_time and left_ms > 0) else None
    can = bool(known and left <= 0)
    if not known:
        text, tone = "还没读到垂钓状态（全景里没有 `msg_type=104`）", "idle"
    elif can:
        text = f"可以垂钓（本周期已钓 {count}/{FISH_PER_CYCLE}）"
        tone = "ok"
    else:
        text = (f"周期冷却中：还要 {fmt_duration(left_ms)}"
                + (f"（到 {fmt_clock(next_cycle)}）" if next_cycle else ""))
        tone = "idle"
    return {"known": known, "left_time": left, "left_ms": left_ms,
            "fish_count": count, "last_fish_time": last, "op_time": op_time,
            "favor": _int(src.get("favor")) or 0,
            "can_fish": can, "next_cycle_ms": next_cycle,
            "fishes_left": (max(0, min(FISH_PER_CYCLE, FISH_PER_CYCLE - count))
                            if can else 0),
            "state_text": text, "tone": tone,
            "raw": dict(src)}


def segment_of(doc: object) -> dict | None:
    """响应原文里找 104 那一段。"""
    for message in _messages_of(doc):
        if _int(message.get("msg_type")) == MSG_FISHERY:
            return message
    return None


def _segment_from_store(store, snapshot_id: int | None) -> dict | None:
    """库里当前快照的归档段（`raw_segment` 存了**每一段**原文，所以不用建表）。"""
    if store is None or snapshot_id is None:
        return None
    try:
        rows = store.query(
            "SELECT json FROM raw_segment WHERE snapshot_id = ? AND msg_type = ? "
            "ORDER BY seg_index LIMIT 1", (int(snapshot_id), MSG_FISHERY))
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    try:
        doc = json.loads(rows[0]["json"])
    except (TypeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _load_override(store, snapshot_id: int | None) -> dict:
    """`meta['fishery.state']` 里「属于当前快照」的发包回写值（不属于就作废）。"""
    if store is None or snapshot_id is None:
        return {}
    try:
        raw = store.get_meta(META_STATE)
    except Exception:  # noqa: BLE001
        return {}
    if not raw:
        return {}
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    if _int(saved.get("snapshot_id")) != int(snapshot_id):
        return {}          # 新快照已经进来了：服务端说了算，旧覆盖作废
    values = saved.get("values")
    return values if isinstance(values, dict) else {}


def save_state(store, seg: dict, *, snapshot_id: int | None = None,
               note: str = "") -> str:
    """把「发包后服务端当场回的状态」记进 meta（带上它属于哪个快照）。

    只认三件事：`left_time` / `fish_count` / `last_fish_time` / `op_time` ——
    这四项就够判「还能不能钓、下次什么时候到点」。
    """
    if store is None:
        return "没有数据库，未回写状态"
    sid = snapshot_id
    if sid is None:
        sid = _int((store.current_snapshot() or {}).get("id"))
    if sid is None:
        return "库里没有快照，未回写状态"
    keep = {key: seg.get(key) for key in
            ("left_time", "fish_count", "last_fish_time", "op_time", "favor")
            if seg.get(key) is not None}
    if not keep:
        return "响应里没有垂钓字段，未回写状态"
    try:
        store.set_meta(META_STATE, json.dumps(
            {"snapshot_id": int(sid), "values": keep, "note": note,
             "saved_ms": _now_ms()}, ensure_ascii=False))
    except Exception as error:  # noqa: BLE001
        return f"回写状态失败：{type(error).__name__}: {error}"
    return ("周期记下了：可继续钓"
            if (_int(keep.get("left_time")) or 0) <= 0
            else f"周期记下了：{fmt_duration(keep.get('left_time'))}后可再钓")


def state_of(store=None, doc: object = None, *, now_ms: int | None = None) -> dict:
    """当前垂钓状态：**优先用手里这份响应**，其次库里当前快照，并叠上发包回写值。"""
    raw = segment_of(doc) if doc is not None else None
    if raw is not None:
        return state(raw)
    if store is None:
        return state(None)
    sid = _int((store.current_snapshot() or {}).get("id"))
    merged = dict(_segment_from_store(store, sid) or {})
    merged.update(_load_override(store, sid))
    return state(merged)


def can_fish(st: dict) -> bool:
    return bool(st.get("can_fish"))


def fishes_left(st: dict) -> int:
    return int(st.get("fishes_left") or 0)


# ============================================================================
# 五、渔场 / 鱼饵厂 / 库存
# ============================================================================


def capacity_of(row: dict | None) -> int:
    """这座建筑的槽位数：库里的 `capacity` → 配置表 `capacity_max`（105026 是 1，105027 是 2）。"""
    row = row or {}
    cap = _int(row.get("capacity"))
    if cap:
        return cap
    return _int(config_of(row.get("item_id")).get("capacity_max")) or 0


def load_factory(store, building_item_id: int, *, now_ms: int | None = None):
    """按建筑 id 取一座「工厂」（渔场也是 `farm_factory` 里的一行）。

    ⚠ 库里的 `capacity` 常是空的（服务端这段没下发），而 `fl.Factory.free_slots` 只认它 ——
    所以这里补一次（配置表 `capacity_max`），否则「有没有空位」会永远判成 0。
    """
    if store is None:
        return None
    for factory in fl.load_factories(store, now_ms=now_ms):
        if factory.item_id == int(building_item_id):
            if not factory.capacity:
                factory.row = dict(factory.row, capacity=capacity_of(factory.row))
            return factory
    return None


def fishery(store, *, now_ms: int | None = None):
    """熊猫垂钓大师（渔场）。"""
    return load_factory(store, BUILDING_FISHERY, now_ms=now_ms)


def bait_factory(store, *, now_ms: int | None = None):
    """鱼饵工厂。"""
    return load_factory(store, BUILDING_BAIT, now_ms=now_ms)


def stock_of(store) -> dict[int, int]:
    """仓库现有量（`store_policy.stock` 是唯一口径）。"""
    try:
        return dict(sp.stock(store))
    except Exception:  # noqa: BLE001
        return {}


def policy_of(store, item_id: int):
    return sp.policy_of(store, item_id)


# ============================================================================
# 六、计划（这一步到底发什么）
# ============================================================================


def harvest_step(factory) -> dict | None:
    """渔场里**已完工**的产物 → 一条 `factory/harvest`（product_ids 合并发）。"""
    if factory is None:
        return None
    ready = list(getattr(factory, "ready", []) or [])
    if not ready:
        return None
    ids = [_int(one.get("product_id")) for one in ready]
    ids = [one for one in ids if one is not None]
    if not ids:
        return None
    names = "、".join(item_name(one.get("item_id")) or str(one.get("item_id"))
                      for one in ready)
    return {"kind": "harvest", "factory_id": factory.id, "product_ids": ids,
            "item_ids": [_int(one.get("item_id")) for one in ready],
            "label": f"收「{names}」（{len(ids)} 件）"}


def plan_round(store, *, now_ms: int | None = None, stock: dict | None = None,
               policies: dict | None = None, settle: int | None = None,
               fishery_house=None, bait_house=None, state_dict: dict | None = None,
               pending_fn=None) -> dict:
    """算出这一轮要做什么 → `{"steps": [...], "notes": [...], "problems": [...]}`。

    顺序（**不能换**）：收完工 → 垂钓 → 等 → 收 → 垂钓 → 等 → 收 → 排产诱饵。
    渔场只有一个槽位，所以「钓完不收」排不进第二条；诱饵排在最后，
    因为它不占渔场、只占鱼饵厂的槽位与原料。

    纯函数：一个请求都不发，也不改库。`fishery_house` / `bait_house` / `state_dict` /
    `stock` / `policies` 都可注入 —— 自检靠它离线复算真分支，不用碰真库。
    """
    now = _now_ms() if now_ms is None else int(now_ms)
    plan: dict = {"now_ms": now, "steps": [], "notes": [], "problems": [],
                  "state": {}, "fishery": None, "bait_factory": None,
                  "stock": {}, "policies": {}, "settle_ms": settle, "harvested": 0,
                  "fished": [], "baits": []}
    if store is None:
        plan["problems"].append("没有可用数据库（--no-db）：读不到渔场队列与库存，一条都不发")
        return plan

    st = state_dict if isinstance(state_dict, dict) and state_dict else \
        state_of(store, now_ms=now)
    plan["state"] = st
    stock_now = dict(stock if stock is not None else stock_of(store))
    plan["stock"] = stock_now
    policies_map = policies if policies is not None else sp.policies(store)
    plan["policies"] = policies_map

    fish_house = fishery_house if fishery_house is not None else fishery(store, now_ms=now)
    bait_h = bait_house if bait_house is not None else bait_factory(store, now_ms=now)
    plan["fishery"] = fish_house
    plan["bait_factory"] = bait_h

    # ---- ① 收掉已完工的（腾出唯一的槽位） ----
    first = harvest_step(fish_house)
    if first:
        plan["steps"].append(first)
        plan["harvested"] += len(first["product_ids"])

    # ---- ② 垂钓 ----
    if fish_house is None:
        plan["problems"].append(
            f"快照里没有「熊猫垂钓大师」（{BUILDING_FISHERY}，Lv27 解锁）—— 建好再来")
    elif not st.get("known"):
        plan["problems"].append("这份快照里没有 `msg_type=104` 垂钓状态 —— "
                                "先点「⟳ 获取最新数据」读到周期再判（不拿猜的判据发包）")
    elif not can_fish(st):
        plan["notes"].append(
            f"本周期已钓 {st['fish_count']} 次，{fmt_duration(st['left_ms'])}后到下一周期"
            + (f"（{fmt_clock(st['next_cycle_ms'])}）" if st.get("next_cycle_ms") else ""))
    else:
        # 渔场槽位：已完工的算腾出来了，别的（还在 10 秒倒计时里的）占着就不能钓
        busy = len([one for one in (fish_house.products or [])
                    if not fl.is_ready_product(one, now_ms=now)])
        if busy > 0:
            soon = min((fl.product_left_ms(one, now_ms=now) or 0)
                       for one in (fish_house.products or [])
                       if not fl.is_ready_product(one, now_ms=now))
            plan["notes"].append(
                f"渔场槽位还被一条产物占着（还要 {fmt_duration(soon)} 才完工）"
                "—— 完工收走才能再垂钓")
        else:
            _plan_fishes(plan, store, st, stock_now, policies_map, settle=settle)

    # ---- ③ 诱饵不够 → 鱼饵厂排产 ----
    _plan_baits(plan, stock_now, policies_map, bait_h, now_ms=now, pending_fn=pending_fn)

    if not plan["steps"] and not plan["problems"] and not plan["notes"]:
        plan["notes"].append("没有要做的（周期没到、库存也不缺）")
    return plan


def _seafood_targets(stock_now: dict, policies_map: dict) -> list[dict]:
    """哪些海鲜该钓：低于下限的，缺口大的先钓；诱饵不够的在下一步跳过。"""
    out: list[dict] = []
    for seafood in SEAFOODS:
        policy = policies_map.get(int(seafood))
        if policy is None or not policy.auto_produce:
            continue
        low = int(policy.min_count or 0)
        if low <= 0:
            continue
        have = int(stock_now.get(int(seafood), 0))
        if have >= low:
            continue
        deficit = low - have
        high = int(policy.max_count or 0)
        if high:
            deficit = min(deficit, max(0, high - have))
        if deficit <= 0:
            continue
        out.append({"seafood_id": int(seafood), "deficit": deficit,
                    "have": have, "min": low, "max": high})
    out.sort(key=lambda one: (-one["deficit"], SEAFOODS.index(one["seafood_id"])))
    return out


def _plan_fishes(plan: dict, store, st: dict, stock_now: dict, policies_map: dict,
                 *, settle: int | None = None) -> None:
    """按周期剩余次数排「垂钓 + 等 + 收」，并把诱饵从本地库存里扣掉（防重复算）。"""
    left_slots = min(MAX_FISH_PER_ROUND, fishes_left(st))
    if left_slots <= 0:
        plan["notes"].append(f"本周期已钓 {st['fish_count']} 次（上限 {FISH_PER_CYCLE}）—— 不再钓")
        return
    targets = _seafood_targets(stock_now, policies_map)
    if not targets:
        plan["notes"].append("三种海鲜都不低于下限（或没开「自动垂钓」）—— 这一轮不钓")
        return
    wait = settle if settle is not None else None
    for target in targets:
        if left_slots <= 0:
            break
        seafood = target["seafood_id"]
        bait = bait_of(seafood)
        need = bait_need(seafood)
        if bait is None:
            plan["notes"].append(f"{item_label(seafood)} 配置表里没有配方 —— 不知道怎么钓")
            continue
        have_bait = int(stock_now.get(int(bait), 0))
        if have_bait < need:
            plan["notes"].append(
                f"缺诱饵：{item_label(seafood)} 要 {need} 份 {item_label(bait)}，"
                f"现有 {have_bait} —— 这一种先不钓")
            continue
        stock_now[int(bait)] = have_bait - need          # 同轮不再重复算同一份诱饵
        plan["steps"].append({"kind": "fish", "seafood_id": int(seafood),
                              "bait_id": int(bait),
                              "label": f"垂钓 {item_label(seafood)}"
                                       f"（耗 {need} 份 {item_name(bait) or bait}）"})
        plan["fished"].append(int(seafood))
        plan["steps"].append({"kind": "settle",
                              "ms": settle_ms(seafood) if wait is None else int(wait),
                              "label": f"等 {settle_ms(seafood) // 1000} 秒（产物完工）"})
        plan["steps"].append({"kind": "harvest_ready", "factory_id": None,
                              "label": "收刚钓上来的那条（执行时按响应回读 product_ids）"})
        left_slots -= 1
    if plan["fished"]:
        plan["notes"].append(
            f"本周期还能钓 {fishes_left(st)} 次 → 这一轮钓 {len(plan['fished'])} 次")


def _plan_baits(plan: dict, stock_now: dict, policies_map: dict, bait_house, *,
                now_ms: int, pending_fn=None) -> None:
    """诱饵低于下限 → 在鱼饵厂排产（一锅 1 份，受槽位与原料限制）。"""
    house = bait_house
    if house is None:
        for bait in BAITS:
            policy = policies_map.get(int(bait))
            if policy is not None and policy.auto_produce and int(policy.min_count or 0) > 0 \
                    and int(stock_now.get(int(bait), 0)) < int(policy.min_count):
                plan["notes"].append(
                    f"缺 {item_label(bait)}，但快照里没有「鱼饵工厂」（{BUILDING_BAIT}）—— 排不了")
        return
    if house.building:
        plan["notes"].append(f"{house.name} 还在建造中（`build_status`≠0）—— 排产会被拒，先不排")
        return
    slots = max(0, capacity_of(house.row) - len(house.products or []))
    planned: list[int] = []
    for bait in BAITS:
        policy = policies_map.get(int(bait))
        if policy is None or not policy.auto_produce:
            continue
        low = int(policy.min_count or 0)
        if low <= 0:
            continue
        have = int(stock_now.get(int(bait), 0))
        inflight = _inflight(house, bait)
        if have + inflight >= low:
            continue
        high = int(policy.max_count or 0)
        want = low - have - inflight
        if high:
            want = min(want, max(0, high - have - inflight))
        if want <= 0:
            continue
        seconds = produce_seconds(bait)
        while want > 0:
            if slots <= 0:
                plan["notes"].append(
                    f"{item_label(bait)} 还差 {want} 份，但鱼饵厂没空位了"
                    f"（{len(house.products or [])}/{house.capacity}）—— 等成品收走再排")
                break
            material = fl.product_config(bait).get("material") or []
            missing = [f"{item_name(one.get('id')) or one.get('id')}×{one.get('count')}"
                       for one in material
                       if int(stock_now.get(int(one.get("id") or 0), 0))
                       < int(one.get("count") or 0)]
            if missing:
                plan["notes"].append(
                    f"{item_label(bait)} 排不了：原料不够（缺 {'、'.join(missing)}）")
                break
            for one in material:                       # 同轮扣料，防「排三锅都当原料够」
                key = int(one.get("id") or 0)
                stock_now[key] = int(stock_now.get(key, 0)) - int(one.get("count") or 0)
            plan["steps"].append({
                "kind": "produce", "item_id": int(bait),
                "label": f"鱼饵厂排产 {item_label(bait)}"
                         f"（{fmt_duration((seconds or 0) * 1000)}一锅）"})
            plan["baits"].append(int(bait))
            planned.append(int(bait))
            slots -= 1
            want -= 1
    if planned:
        plan["notes"].append(
            f"诱饵低于下限 → 本轮排产 {len(planned)} 锅（"
            + "、".join(item_name(b) or str(b) for b in planned) + "）")


def _inflight(house, item_id: int) -> int:
    """这座厂里**没完工**的某种产物份数（完工的会被收掉，不重复压需求）。"""
    if house is None:
        return 0
    total = 0
    for product in getattr(house, "growing", []) or []:
        if _int(product.get("item_id")) == int(item_id):
            total += 1
    return total


# ============================================================================
# 七、请求（签名真算，但不发）
# ============================================================================


def build_batch(fishery_id: object, seafood_id: object, token: str | None = None,
                fv: str | int | None = None, ts: int | None = None):
    """造一条 `fishery/fish`（参数顺序与抓包**逐字节一致**，所以 sig 也对得上）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    fid, sid = _int(fishery_id), _int(seafood_id)
    if fid is None:
        raise SystemExit("✗ 垂钓要 `fishery_id`（渔场实例 id，也就是熊猫垂钓大师那座建筑的 id）")
    if sid is None:
        raise SystemExit("✗ 垂钓要 `seafood_id`（钓哪种海鲜：207001 鱼肉 / 207002 龙虾 / 207003 小鸭羽毛）")
    params = {"fishery_id": fid, "seafood_id": sid, "rainbow_coin": RAINBOW_UNDEFINED}
    body, body_params, used_ts = lover_api.build_signed_body(ENDPOINT_FISH, params,
                                                             real_token, used_fv, ts)
    request_text = lover_api.build_request_text(PATH_FISH, body)
    return fl.Batch(endpoint=ENDPOINT_FISH, path=PATH_FISH, params=params, body=body,
                    ts=used_ts,
                    signing_payload=lover_api.signing_payload(PATH_FISH, body_params),
                    request_text=request_text.replace(real_token, credentials.mask(real_token)),
                    kind="fish", factory_id=fid, item_id=sid)


def preview_round(store, token: str | None = None, *, fv: str | int | None = None,
                  now_ms: int | None = None, settle: int | None = None) -> dict:
    """预演：把计划里**现在就能签名**的步骤算成请求，动态的那些只写说明。"""
    plan = plan_round(store, now_ms=now_ms, settle=settle)
    items: list[dict] = []
    dynamic: list[str] = []
    for step in plan["steps"]:
        kind = step.get("kind")
        try:
            if kind == "fish":
                batch = build_batch(plan["fishery"].id if plan["fishery"] else None,
                                    step["seafood_id"], token, fv)
                items.append({"label": f"{step['label']}  ts={batch.ts}", "ts": batch.ts,
                              "path": batch.path, "params": batch.params,
                              "body": batch.body,
                              "request_text": batch.request_text,
                              "signing": batch.signing_payload.replace(
                                  credentials.resolve_token(token),
                                  credentials.mask(credentials.resolve_token(token)))})
            elif kind == "harvest":
                batch = fl.plan_harvest(plan["fishery"], token=token, fv=fv)
                items.append({"label": f"{step['label']}  ts={batch.ts}", "ts": batch.ts,
                              "path": batch.path, "params": batch.params,
                              "body": batch.body,
                              "request_text": batch.request_text,
                              "signing": batch.signing_payload.replace(
                                  credentials.resolve_token(token),
                                  credentials.mask(credentials.resolve_token(token)))})
            elif kind == "produce":
                batch = fl.plan_produce(plan["bait_factory"], step["item_id"],
                                        token=token, fv=fv)
                items.append({"label": f"{step['label']}  ts={batch.ts}", "ts": batch.ts,
                              "path": batch.path, "params": batch.params,
                              "body": batch.body,
                              "request_text": batch.request_text,
                              "signing": batch.signing_payload.replace(
                                  credentials.resolve_token(token),
                                  credentials.mask(credentials.resolve_token(token)))})
            elif kind == "settle":
                dynamic.append(f"等 {step['ms'] // 1000} 秒（不占请求数）")
            elif kind == "harvest_ready":
                dynamic.append("收刚钓上来的那条：`product_ids` 在响应里才知道，"
                               "所以执行时读库再拼一条 `factory/harvest`")
        except SystemExit as error:
            plan["problems"].append(str(error).strip())
            break
    plan["requests"] = items
    plan["dynamic"] = dynamic
    return plan


# ============================================================================
# 八、执行（发包 + 回写）
# ============================================================================


def _send(batch, *, timeout: float, use_proxy: bool):
    sender = SENDER or fl.send_batch
    return sender(batch, timeout=timeout, use_proxy=use_proxy)


def _result_note(code: object, doc: object = None) -> str:
    if isinstance(doc, dict) and doc.get("error_msg"):
        return str(doc.get("error_msg"))
    return RESULT_NOTES.get(_int(code) or -1, "") if code is not None else ""


def apply_fish_response(store, doc: object, *, seafood_id: object = None,
                        source: str = "", note: str = "") -> dict:
    """`fishery/fish` 响应回写：**104 先记周期**，有 `msg_type=9` 就按工厂生产回写。

    104 是这条产线最要紧的一段：`left_time` / `fish_count` 决定「还能不能钓」，
    不记它，下一拍就会拿着旧周期再去发一条（服务端只会拒）。
    """
    out: dict = {"applied": [], "state": "", "errors": [], "need_refresh": False}
    messages = _messages_of(doc)
    seg = segment_of(doc)
    if seg is not None and store is not None:
        out["state"] = save_state(store, seg, note=note or "垂钓")
    produced = any(_int(one.get("msg_type")) == fl.MSG_FACTORY_PRODUCE for one in messages)
    if produced and store is not None:
        report = fl.apply_factory_produce_response(
            store, doc, source=source or "", note=note or "垂钓产物入队")
        out["applied"].append(report)
        out["errors"] += list(report.errors or [])
    elif seg is None:
        out["need_refresh"] = True
        out["errors"].append("响应里既没有 `msg_type=104` 也没有产物段 —— 本地判不出发生了什么")
    else:
        # 只有 104（没有 9/102）：产物细节不可知 → 让调用方刷一次，别拿猜的写库
        out["need_refresh"] = True
    return out


def send_fish(store, fishery_id: object, seafood_id: object, token: str | None = None, *,
              fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False, at_ms: int | None = None) -> dict:
    """发**一条**垂钓（不重试）。返回 `{"status", "message", ...}`，与 `farm_terrain.run` 同款。"""
    base = {"kind": "fish", "seafood_id": _int(seafood_id), "factory_id": _int(fishery_id)}
    try:
        batch = build_batch(fishery_id, seafood_id, token, fv)
        fl.verify_batch(batch, token=token, fv=fv)
    except SystemExit as error:
        return {**base, "status": "skipped", "message": str(error).strip(), "src": "local"}
    try:
        _req, resp_text, status, payload, req_path, resp_path = _send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
        return {**base, "status": "error", "src": "network", "ts": batch.ts,
                "message": f"网络错误（未重试）：{type(error).__name__}: {error}"}
    try:
        doc = json.loads(payload)
    except json.JSONDecodeError:
        return {**base, "status": "error", "src": "protocol", "ts": batch.ts,
                "message": f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]}"}
    code = doc.get("result") if isinstance(doc, dict) else None
    out = {**base, "http": status, "code": code, "ts": batch.ts,
           "req_path": str(req_path), "resp_path": str(resp_path)}
    if status != 200 or code != 1:
        why = _result_note(code, doc)
        message = (f"未被受理（HTTP {status} result={_s(code)}"
                   + (f"：{why}）" if why else "）"))
        # 被拒 → **先取最新数据再判**（与蜂箱 20046 同一条纪律）：本地那份「周期」很可能
        # 是旧的（本号实测：以为能钓，服务端回 20041 太累了）。刷一次只读全景，把真相写清楚；
        # 但**不重发** —— 冷却期再发一条还是同一个结果，白跑。
        if store is not None and _int(code) in (20041, 20046, 20003):
            freshen = REFRESH or refresh
            fresh_note = freshen(store, token, fv=fv, timeout=timeout,
                                 use_proxy=use_proxy)
            after = state_of(store)
            message += f"｜{fresh_note}：{after['state_text']}"
            out["refreshed"] = fresh_note
            out["state"] = after
        return {**out, "status": "error", "src": "server", "message": message}
    applied = apply_fish_response(store, doc, seafood_id=seafood_id,
                                  source=f"fishery-fish:{batch.ts}",
                                  note=f"垂钓 {item_label(seafood_id)}")
    out["writeback"] = applied["state"] or "未回写状态"
    out["need_refresh"] = bool(applied["need_refresh"])
    if applied["errors"]:
        out["writeback_errors"] = list(applied["errors"])
    seg = segment_of(doc) or {}
    st = state(seg) if seg else {}
    out.update({"status": "ok", "src": "server", "state": st,
                "message": st.get("state_text") or "垂钓已受理"})
    return out


def send_harvest(store, factory, token: str | None = None, *, fv: str | int | None = None,
                 timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False) -> dict:
    """收渔场里已完工的产物（走**普通** `factory/harvest`，回写也用它那一套）。"""
    base = {"kind": "harvest", "factory_id": getattr(factory, "id", None)}
    try:
        batch = fl.plan_harvest(factory, token=token, fv=fv)
        fl.verify_batch(batch, token=token, fv=fv)
    except SystemExit as error:
        return {**base, "status": "skipped", "message": str(error).strip(), "src": "local"}
    try:
        _req, _resp, status, payload, req_path, resp_path = _send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001
        return {**base, "status": "error", "src": "network", "ts": batch.ts,
                "message": f"网络错误（未重试）：{type(error).__name__}: {error}"}
    try:
        doc = json.loads(payload)
    except json.JSONDecodeError:
        return {**base, "status": "error", "src": "protocol", "ts": batch.ts,
                "message": f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]}"}
    code = doc.get("result") if isinstance(doc, dict) else None
    out = {**base, "http": status, "code": code, "ts": batch.ts,
           "req_path": str(req_path), "resp_path": str(resp_path),
           "product_ids": list(batch.product_ids)}
    if status != 200 or code != 1:
        why = _result_note(code, doc)
        return {**out, "status": "error", "src": "server",
                "message": f"未被受理（HTTP {status} result={_s(code)}"
                           + (f"：{why}）" if why else "）")}
    report = fl.apply_factory_harvest_response(store, doc,
                                               source=f"fishery-harvest:{batch.ts}",
                                               note="垂钓产物收获")
    out["writeback"] = report.summary()
    if not report.ok:
        out["writeback_errors"] = list(report.errors or [])
    return {**out, "status": "ok", "src": "server",
            "message": report.summary() or "已收"}


def send_produce(store, factory, item_id: int, token: str | None = None, *,
                 fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
                 use_proxy: bool = False) -> dict:
    """鱼饵厂排产一锅（走**普通** `factory/produce`）。"""
    base = {"kind": "produce", "item_id": int(item_id),
            "factory_id": getattr(factory, "id", None)}
    try:
        batch = fl.plan_produce(factory, item_id, token=token, fv=fv)
        fl.verify_batch(batch, token=token, fv=fv)
    except SystemExit as error:
        return {**base, "status": "skipped", "message": str(error).strip(), "src": "local"}
    try:
        _req, _resp, status, payload, req_path, resp_path = _send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001
        return {**base, "status": "error", "src": "network", "ts": batch.ts,
                "message": f"网络错误（未重试）：{type(error).__name__}: {error}"}
    try:
        doc = json.loads(payload)
    except json.JSONDecodeError:
        return {**base, "status": "error", "src": "protocol", "ts": batch.ts,
                "message": f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]}"}
    code = doc.get("result") if isinstance(doc, dict) else None
    out = {**base, "http": status, "code": code, "ts": batch.ts,
           "req_path": str(req_path), "resp_path": str(resp_path)}
    if status != 200 or code != 1:
        why = _result_note(code, doc)
        return {**out, "status": "error", "src": "server",
                "message": f"未被受理（HTTP {status} result={_s(code)}"
                           + (f"：{why}）" if why else "）")}
    report = fl.apply_factory_produce_response(store, doc,
                                               source=f"fishery-bait:{batch.ts}",
                                               note="鱼饵厂排产")
    out["writeback"] = report.summary()
    if not report.ok:
        out["writeback_errors"] = list(report.errors or [])
    return {**out, "status": "ok", "src": "server",
            "message": report.summary() or "已排产"}


def run_round(store, token: str | None = None, *, fv: str | int | None = None,
              timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
              settle: int | None = None, delay_ms: int = DEFAULT_STEP_DELAY_MS,
              sink=None, now_ms: int | None = None) -> dict:
    """执行一轮（收 → 钓 → 等 → 收 → 钓 → 等 → 收 → 排产诱饵），**一条一条发、失败即停**。

    `settle` 覆盖「等多久再收」（自检传 0，绝不真等 10 秒）；`sink` 收进度文本。
    """
    def emit(text: str) -> None:
        if sink is not None:
            try:
                sink(text)
            except Exception:  # noqa: BLE001
                pass

    plan = plan_round(store, now_ms=now_ms, settle=settle)
    rows: list[dict] = []
    out = {"steps": rows, "plan": plan, "sent": 0, "status": "skipped",
           "errors": list(plan["problems"]), "notes": list(plan["notes"]),
           "need_refresh": False, "fished": 0, "harvested": 0, "baits": 0}
    if plan["problems"]:
        emit("✗ " + plan["problems"][0])
        return out
    if not plan["steps"]:
        emit("· " + (plan["notes"][0] if plan["notes"] else "没有要做的事"))
        return out

    for index, step in enumerate(plan["steps"], 1):
        kind = step.get("kind")
        if kind == "settle":
            emit(f"[{index}/{len(plan['steps'])}] 等 {step['ms'] // 1000} 秒"
                 "（产物 10 秒完工，等它到点再收）…")
            _sleep(int(step["ms"]))
            continue
        if kind == "harvest_ready":
            # 钓完那条的 product_id 只有响应里才有 → 现读库再拼（不在计划里猜）
            house = fishery(store, now_ms=_now_ms())
            step_now = harvest_step(house)
            if step_now is None:
                emit(f"[{index}/{len(plan['steps'])}] 没有可收的产物"
                     "（可能还没到点或已被收走）—— 跳过")
                out["need_refresh"] = True
                continue
            step = step_now
            kind = "harvest"

        emit(f"[{index}/{len(plan['steps'])}] {step['label']} …")
        if kind == "fish":
            house = plan["fishery"] or fishery(store)
            result = send_fish(store, house.id if house else None, step["seafood_id"],
                               token, fv=fv, timeout=timeout, use_proxy=use_proxy)
            if result.get("status") == "ok":
                out["fished"] += 1
        elif kind == "harvest":
            house = plan["fishery"] or fishery(store)
            result = send_harvest(store, house, token, fv=fv, timeout=timeout,
                                  use_proxy=use_proxy)
            if result.get("status") == "ok":
                out["harvested"] += len(result.get("product_ids") or [])
        elif kind == "produce":
            result = send_produce(store, plan["bait_factory"], step["item_id"], token,
                                  fv=fv, timeout=timeout, use_proxy=use_proxy)
            if result.get("status") == "ok":
                out["baits"] += 1
        else:
            result = {"status": "skipped", "message": f"不认识的步骤 {kind}"}
        rows.append(result)
        if result.get("need_refresh"):
            out["need_refresh"] = True
        emit("    → " + str(result.get("status")) + "：" + str(result.get("message")))
        if result.get("status") in ("error", "skipped"):
            out["errors"].append(str(result.get("message")))
            break
        out["sent"] += 1
        if delay_ms and index < len(plan["steps"]):
            _sleep(int(delay_ms))
    out["status"] = "ok" if out["sent"] else "skipped"
    return out


# ============================================================================
# 九、从库里取状态 / 刷新
# ============================================================================


def refresh(store, token: str | None = None, *, fv: str | int | None = None,
            timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False) -> str:
    """取一次最新全景并入库（1 条只读）→ 一句人话。失败不抛。"""
    try:
        import lover_fetch
        result = lover_fetch.fetch(token=token, fv=fv, timeout=timeout,
                                   use_proxy=use_proxy, pace_reason="script", force=True)
        if not result.ok:
            return f"刷新失败（{result.error}）"
        if store is not None:
            meta = {"size": result.size, "status": f"HTTP {result.status}", "date": "",
                    "request": (result.request_text or "").split("\n", 1)[0].strip()}
            store.save_snapshot(result.doc, meta, source=str(result.response_path or ""),
                                kind="fetch")
        return "已取最新全景"
    except Exception as error:  # noqa: BLE001
        return f"刷新失败（{type(error).__name__}: {error}）"


def describe(state_dict: dict | None = None, *, store=None) -> str:
    """一行摘要（操作行 / CLI 共用）。"""
    st = state_dict if isinstance(state_dict, dict) and state_dict else state_of(store)
    return st.get("state_text") or "还没读到垂钓状态"


# ============================================================================
# 十、自检（离线，绝不发包 / 绝不真等）
# ============================================================================


def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    catalog_mod.get_catalog()
    now = 1793268469673          # 抓包里第 2 次垂钓的 op_time

    # ---- 状态：两段抓包原文 ----
    first = {"last_fish_time": 1793268261713, "left_time": -1, "favor": 0,
             "op_time": 1793268387536, "msg_type": 104, "fish_count": 1}
    second = {"last_fish_time": 1793268442214, "left_time": 10772541, "favor": 0,
              "op_time": 1793268469673, "msg_type": 104, "fish_count": 2}
    st = state(first)
    check("第 1 次垂钓后 left_time=-1 → 还能钓（本周期已钓 1/2）",
          st["can_fish"] and st["fishes_left"] == 1 and "可以垂钓" in st["state_text"],
          st["state_text"])
    st2 = state(second)
    check("第 2 次垂钓后 left_time>0 → 周期冷却、不能再钓",
          (not st2["can_fish"]) and st2["fishes_left"] == 0
          and "周期冷却中" in st2["state_text"], st2["state_text"])
    check("下一周期时刻 = op_time + left_time（≈3 小时，本地可算不用轮询）",
          st2["next_cycle_ms"] == 1793268469673 + 10772541
          and abs(st2["left_ms"] - 3 * 3600_000) < 60_000,
          f"{st2['next_cycle_ms']} / {fmt_duration(st2['left_ms'])}")
    check("没有 104 段时明说「还没读到」，不瞎判成可钓",
          (not state(None)["can_fish"]) and "还没读到" in state(None)["state_text"],
          state(None)["state_text"])

    # ---- 诱饵 ↔ 海鲜（配置表配对） ----
    check("三种诱饵各配一种海鲜（配置表 material，不写死）",
          (bait_of(207001), bait_of(207002), bait_of(207003)) == (206001, 206002, 206003)
          and seafood_of(206001) == 207001, f"{bait_of(207001)}/{bait_of(207002)}")
    check("一次垂钓只耗 1 份诱饵", all(bait_need(s) == 1 for s in SEAFOODS), "")
    check("垂钓产物 10 秒完工（配置表 time_produce）→ 等 12 秒再收",
          produce_seconds(207001) == 10 and settle_ms(207001) == 12_000,
          f"{produce_seconds(207001)} / {settle_ms(207001)}")

    # ---- 签名：抓包 ts 逐字节复现 ----
    token = "<ACCESS_TOKEN>"
    batch = build_batch(9219563271, 207001, token, "3091", ts=1793268263249)
    check("垂钓 body 与抓包逐字节一致（172 字节，sig 完全相同）",
          batch.body == (
              "fishery_id=9219563271&seafood_id=207001&rainbow_coin=undefined"
              "&access_token=<ACCESS_TOKEN>&fv=3091"
              "&ts=1793268263249&sig=ed3a3080619c0d190647909d271e8e06"),
          batch.body[-60:])
    check("`rainbow_coin` 原样发字面量 undefined（照抄客户端，不改写）",
          "rainbow_coin=undefined" in batch.body, batch.body[:80])
    fl.verify_batch(batch, token, "3091")
    check("body 与签名自洽（verify_batch 不抛）", True, "")

    # ---- 计划：用假 store 走一遍（不碰真库） ----
    plan = _plan_with_fixture(second)
    kinds = [step["kind"] for step in plan["steps"]]
    check("周期冷却中 → 一条垂钓都不排（只给说明）",
          "fish" not in kinds and any("到下一周期" in one for one in plan["notes"]),
          f"{kinds} / {plan['notes']}")

    plan = _plan_with_fixture(first, growing_one=True)
    check("渔场槽位被一条未完工产物占着 → 不排垂钓（capacity=1，不收就排不进）",
          "fish" not in [s["kind"] for s in plan["steps"]]
          and any("槽位还被" in one for one in plan["notes"]), str(plan["notes"]))

    plan = _plan_with_fixture(first, ready_one=True,
                              stock={206001: 5, 206002: 5, 206003: 5})
    kinds = [step["kind"] for step in plan["steps"]]
    check("可钓 + 已完工产物 → 先收再钓，钓完等一会儿再收（顺序不能换）",
          kinds[:4] == ["harvest", "fish", "settle", "harvest_ready"], f"{kinds}")
    check("等多久来自配置（自检传 settle=0 覆盖：10 秒产物 + 2 秒余量）",
          settle_ms(207001) == 12_000 and plan["settle_ms"] == 0,
          f"{plan['steps'][2]['ms']} / {settle_ms(207001)}")

    fresh = {"left_time": -1, "fish_count": 0, "op_time": 1793268387536,
             "last_fish_time": 0, "favor": 0, "msg_type": 104}
    plan = _plan_with_fixture(fresh, stock={206001: 5, 206002: 5, 206003: 5})
    check("本周期一次没钓 → 排满 2 次（每次都是 钓→等→收 三步）",
          [s["kind"] for s in plan["steps"]] ==
          ["fish", "settle", "harvest_ready", "fish", "settle", "harvest_ready"],
          str([s["kind"] for s in plan["steps"]]))

    plan = _plan_with_fixture(fresh, stock={206001: 1, 206002: 0, 206003: 0})
    check("只有 1 份鱼饵 → 只钓 1 次（鱼肉），缺诱饵那两种跳过并说清",
          len(plan["fished"]) == 1 and plan["fished"] == [207001]
          and sum(1 for one in plan["notes"] if "缺诱饵" in one) >= 2,
          f"{plan['fished']} / {plan['notes']}")

    plan = _plan_with_fixture(fresh, with_policy_bait=True)
    check("诱饵低于下限 → 在鱼饵厂排产（一锅 1 份），不占渔场槽位",
          [s for s in plan["steps"] if s["kind"] == "produce"]
          and plan["baits"], str(plan["notes"]))

    plan = _plan_with_fixture(fresh, with_policy_bait=True, bait_occupied=2)
    check("鱼饵厂没空位 → 不排产，只说「等成品收走再排」",
          not plan["baits"] and any("没空位" in one for one in plan["notes"]),
          str(plan["notes"]))

    # ---- 结果码 ----
    check("20003 / 20041 / 20046 都有人话（不是裸数字）",
          "栏位" in RESULT_NOTES[20003] and "太累了" in RESULT_NOTES[20041]
          and "垂钓" in RESULT_NOTES[20046], "")

    # ---- 被 20041 拒（本号 2026-10-29 实测）→ 先刷新再判，不重发 ----
    global SENDER, REFRESH
    real_sender, real_refresh = SENDER, REFRESH
    SENDER = lambda _batch, **_kw: ("", "", 200,
                                    json.dumps({"result": 20041,
                                                "error_msg": "钓鱼大师太累了"}),
                                    Path("req.txt"), Path("resp.txt"))
    REFRESH = lambda *_a, **_k: "已取最新全景（自检垫片）"
    try:
        refused = send_fish(_NullStore(second), 9219563271, 207001, token, fv="3091")
    finally:
        SENDER, REFRESH = real_sender, real_refresh
    check("被 20041 拒 → 报「太累了」+ 刷新后说清周期（不重发第二条）",
          refused.get("status") == "error" and "太累了" in str(refused.get("message"))
          and "周期冷却中" in str(refused.get("message"))
          and refused.get("refreshed") == "已取最新全景（自检垫片）",
          str(refused.get("message"))[:120])

    widest = max((len(name) for name, _ok, _d in checks), default=0)
    failed = 0
    for name, ok, detail in checks:
        mark = "✓" if ok else "✗"
        print(f"  {mark} {name.ljust(widest)}"
              + (f"  ｜ {detail}" if detail and not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(checks) - failed}/{len(checks)} 通过"
          + ("" if not failed else f" ｜ ✗ {failed} 项"))
    return 1 if failed else 0


def _plan_with_fixture(seg: dict, *, ready_one: bool = False, growing_one: bool = False,
                       stock: dict | None = None, with_policy_bait: bool = False,
                       bait_slots: int = 2, bait_occupied: int = 0) -> dict:
    """自检专用：造假工厂 / 假库存 / 假策略，跑 `plan_round` 的真分支（不发包、不碰库）。

    为什么不连真库：计划要能离线复算 —— 真库随时在变，断言就会随机红。
    依赖全部从参数注进去（`fishery_house` / `bait_house` / `state_dict` / `stock` /
    `policies`），不 monkeypatch 模块全局。
    """
    store = _NullStore(seg)
    now = int(seg.get("op_time") or _now_ms())
    products: list[dict] = []
    if ready_one:
        products.append({"product_id": 15825653959, "item_id": 207001,
                         "left_time": -1, "produce_start_time": now - 60_000})
    if growing_one:
        products.append({"product_id": 15825653960, "item_id": 207001,
                         "left_time": 6_000, "produce_start_time": now - 4_000})
    house = _FakeFactory(9219563271, 105026, products=products, capacity=1, now_ms=now)
    bait_products = [{"product_id": 15825653970 + index, "item_id": 206003,
                      "left_time": 60_000, "produce_start_time": now - 1_000}
                     for index in range(max(0, int(bait_occupied)))]
    bait_house = _FakeFactory(9219563272, 105027, products=bait_products,
                              capacity=bait_slots, now_ms=now)
    stock_now = {207001: 0, 207002: 0, 207003: 0, 206001: 0, 206002: 0, 206003: 0,
                 201007: 99, 201002: 99}
    stock_now.update(stock or {})
    policies = {seafood: _Policy(seafood, low=4, high=0, auto=True) for seafood in SEAFOODS}
    if with_policy_bait:
        policies[206001] = _Policy(206001, low=2, high=4, auto=True)
    return plan_round(store, now_ms=now, settle=0, stock=stock_now, policies=policies,
                      fishery_house=house, bait_house=bait_house,
                      state_dict=state(seg))


class _NullStore:
    """自检用的最小 Store：只回答「当前快照」与「104 段原文」，写操作全部拒绝。"""

    def __init__(self, seg: dict):
        self._seg = dict(seg or {})

    def current_snapshot(self):
        return {"id": 1}

    def query(self, *_args, **_kwargs):
        return [{"json": json.dumps(self._seg, ensure_ascii=False)}]

    def get_meta(self, _key):
        return None

    def table_rows(self, _table, **_kwargs):
        return []


class _Policy:
    """自检用的最小策略对象（与 `store_policy.Policy` 同字段）。"""

    def __init__(self, item_id: int, *, low: int, high: int, auto: bool):
        self.item_id = item_id
        self.min_count = low
        self.max_count = high
        self.auto_produce = auto
        self.auto_sell = False
        self.configured = True
        self.category = 2


class _FakeFactory(fl.Factory):
    """自检用的假工厂（继承真 `Factory`，所以 `ready` / `free_slots` 的口径是真的）。"""

    def __init__(self, factory_id: int, item_id: int, *, products: list, capacity: int,
                 now_ms: int):
        super().__init__(row={"id": factory_id, "item_id": item_id,
                              "capacity": capacity, "build_status": 0},
                         products=list(products), now_ms=now_ms)


# ============================================================================
# 十一、CLI
# ============================================================================


def _state_lines(store) -> list[str]:
    st = state_of(store)
    lines = [f"垂钓状态：{st['state_text']}"]
    if st.get("op_time"):
        lines.append(f"  上次处理 {fmt_clock(st['op_time'])} ｜ 上次垂钓 "
                     f"{fmt_clock(st.get('last_fish_time'))}"
                     f" ｜ 本周期已钓 {st['fish_count']}/{FISH_PER_CYCLE}")
    house = fishery(store)
    if house is None:
        lines.append(f"  渔场：快照里没有 {BUILDING_FISHERY}（熊猫垂钓大师）")
    else:
        lines.append(f"  渔场：{house.describe()}")
    bait = bait_factory(store)
    if bait is not None:
        lines.append(f"  鱼饵厂：{bait.describe()}")
    stock_now = stock_of(store)
    for item_id in BAITS + SEAFOODS:
        policy = policy_of(store, item_id)
        lines.append(f"  {item_label(item_id):<16} 现有 {stock_now.get(item_id, 0):>3}"
                     f" ｜ 下限 {policy.min_count} / 上限 {policy.max_count or '不限'}"
                     f" ｜ 自动{'开' if policy.auto_produce else '关'}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(
        description="农场「鱼饵垂钓」：鱼饵工厂排产 + 熊猫垂钓大师垂钓/收获")
    parser.add_argument("--state", action="store_true", help="打印垂钓状态与库存（不发包）")
    parser.add_argument("--refresh", action="store_true", help="先取一次最新全景（1 条只读）")
    parser.add_argument("--round", action="store_true", help="只预演这一轮要发什么（不发包）")
    parser.add_argument("--send", action="store_true", help="真的执行这一轮（会发包）")
    parser.add_argument("--fish", metavar="SEAFOOD_ID", type=int,
                        help="只钓这一种（207001 鱼肉 / 207002 龙虾 / 207003 小鸭羽毛）")
    parser.add_argument("--settle", metavar="MS", type=int, default=None,
                        help="钓完等多久再收（默认读配置：10 秒 + 2 秒余量）")
    parser.add_argument("--json", action="store_true", help="把结果打成 JSON")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    import lover_db  # noqa: E402  （只在需要库时才 import）
    import paths  # noqa: E402

    store = lover_db.Store(paths.DB_PATH)
    try:
        if args.refresh:
            print(refresh(store))
        if args.fish:
            house = fishery(store)
            if house is None:
                print(f"✗ 快照里没有渔场（{BUILDING_FISHERY}）")
                return 2
            result = send_fish(store, house.id, args.fish)
            print(("✓ " if result.get("status") == "ok" else "✗ ")
                  + str(result.get("message")))
            return 0 if result.get("status") == "ok" else 1
        if args.send:
            result = run_round(store, settle=args.settle,
                               sink=lambda text: print("  " + text))
            if args.json:
                print(json.dumps({key: value for key, value in result.items()
                                  if key not in ("plan",)}, ensure_ascii=False, indent=2))
            print(f"发送 {result['sent']} 条 ｜ 钓 {result['fished']} 次 ｜ "
                  f"收 {result['harvested']} 件 ｜ 排产 {result['baits']} 锅")
            if result["errors"]:
                print("✗ " + "；".join(result["errors"][:3]))
            return 0 if result["status"] == "ok" else 1
        if args.round:
            plan = preview_round(store, settle=args.settle)
            print(f"这一轮 {len(plan['steps'])} 步 / {len(plan['requests'])} 条可签名的请求")
            for step in plan["steps"]:
                print(f"  · {step['label']}")
            for note in plan["notes"]:
                print(f"  i {note}")
            for problem in plan["problems"]:
                print(f"  ✗ {problem}")
            for entry in plan["requests"]:
                print("\n── " + entry["label"])
                print("   " + entry["request_text"].split("\n")[-1])
            return 0
        for line in _state_lines(store):
            print(line)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
