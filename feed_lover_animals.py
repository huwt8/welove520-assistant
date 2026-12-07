#!/usr/bin/env python3
"""恋人空间 —— 动物喂养（`POST /v1/game/farm/animals/feed`）+ **本地校验** + 数据库回写。

⚠ **这是写操作**（会真的把饲料喂掉、真的开始生产）。纪律与种植/收获/工厂脚本一致：

* **默认 dry-run**：不加 `--send` 只打印将要发出的请求（含新 ts 与实时算出的 sig）。
* **数据全部来自数据库**：哪只动物能喂、仓库里有多少饲料，都读 `lover_db` 的当前快照；
  物种/产物/饲料的对应关系读 `data/catalog/farm_catalog_full.json`（`catalog`）。
* **ts 逐条新取、sig 逐条重算**：绝不复用旧 ts / 旧签名（复用就是 2026-10-15 那次「账号异常」的成因）。
* **发送前三重校验**（本地自洽签名 / 前置校验 / 复核算法），任一不过就**不发**。
* **不重试**：任一请求失败（非 200 或 result!=1）立即停止，且**不碰数据库**。
* **条数上限**：单次默认最多 60 只 / 4 条请求，逐条间隔默认 2s；原始报文落盘
  `data/responses/animals-feed-<ts>-<product_id>.req.txt` / `.resp.txt`。

请求形态（设备端 bundle `APIFeed`；抓包 #22374 实证）
----------------------------------------------------
    POST /v1/game/farm/animals/feed
    item_id=202001
    &yards_info=[{"yard_id":"9362689331","animals":[{"id":185673946,"last_interval":0}, …]}]
    &access_token=…&fv=3091&ts=1792157779196&sig=0aff05ab0fa21f0769465df9a74b153a

`yards_info` 是**紧凑 JSON 字符串**（键顺序 `yard_id` → `animals` → 每只 `id` → `last_interval`），
`yard_id` 是**字符串**（设备端拿对象键当 id，对象键必然是字符串），`last_interval` 恒为 `0`。

⚠ 本次分析的核心：**请求里没有饲料，item_id 是「动物产物」不是「饲料」**
--------------------------------------------------------------------------------
#22374 请求 `item_id=202001`，而响应 `msg_type 102` 实际扣的是 `items_cost:[{item_id:203001,count:6}]`
（6 只鸡 × 1 份鸡饲料）。原因在配置表里写得明明白白，是一条**三跳链**：

    栏 103001 鸡舍 ──(animal_item_id)──▶ 104001 母鸡 ──(animal_item_id)──▶ 202001 鸡蛋
                              202001 鸡蛋 ──(material[0] = {count:1,id:203001})──▶ 203001 鸡饲料

也就是说「不同动物要吃对应饲料」这件事**只能由 item_id 隐含**（202001→203001、202002→203002…），
请求本身既不带饲料 ID 也不带份数。设备端 `sendAnimalsFeed()` 永远按**单一** `o.item_id` 聚合，
一品种一条请求，从不会混 —— 那我们就必须自己保证同样的事，并把这些校验都放到**发包之前**：

1. **品种 ↔ 产物一致**：一条请求只放同一物种的动物，`item_id` 必须等于该物种的产物 ID；
   混品种 = 请求语义自相矛盾（服务端只有一种饲料可扣），本地直接拒绝；
2. **栏 ↔ 物种一致**：动物所属栏的配置（`103xxx.animal_item_id`）必须就是这个物种，
   栏容量也不能超（防脏数据 / 防串栏）；
3. **饲料够不够**：需求 = 每只 `material[0].count` 之和，必须 ≤ 仓库里该饲料的现有量；
   不够就**明确报出缺多少**并拒绝发送（服务端对「饲料不足」的行为没有抓包证据，不赌）；
4. **只喂「可喂」的动物**：状态口径照抄客户端 `getStatus()`/`checkFeedState()`：

   | 状态 | 判定 | 该做什么 |
   |---|---|---|
   | `idle` 空闲 | `last_feed_time < 0`（从未喂过，`TEMP_TIME=-1`） | **可喂**（本次的目标） |
   | `producing` 生产中 | `last_feed_time + time_produce > now` | 等它产出，不要喂 |
   | `ready` 待收 | `product_status == 1`（`PRODUCT_STATUS.FINISH`） | 该去收产物，不要喂 |
   | `stale` 已过期 | 过了产出时间但 `product_status` 仍是 0（服务端还没标 FINISH） | 等刷新/该收，**别喂**（白扣饲料） |

响应语义（与客户端 bundle 的消息常量表对齐）
--------------------------------------------
    msg_type 7   ANIMAL_FEED        {"yards":[{"id":栏,"animals":[{"animal_id","last_feed_time"}]}]}
    msg_type 102 WAREHOUSE_CHANGE   {"warehouses":[{"category":2,"items_cost":[{"item_id":203001,"count":6}]}]}
    （msg_type 8 ANIMAL_HARVEST=收获、13 ANIMAL_ADD=买动物、94 ANIMAL_RIPENING=到点推送）

数据库回写（`--send` 成功后自动执行；也可用 `--apply-response 报文` 离线补账）
------------------------------------------------------------------------------
* **每只动物一行** `farm_yard_animal`：`last_feed_time` 用响应值（权威），
  `product_status` 置 0（开始生产，复刻客户端 `onFeed`），
  `left_time = last_feed_time + time_produce×1000 − op_time`（**与 panorama 同一口径**：
  这是「距产出的剩余毫秒」，负数=已过；本次用 #22374 前后两份快照实测校准过）；
* **仓库**：按响应 `items_cost` 扣对应饲料（`category=2`），并记下「配置表推算 vs 响应实扣」的差异；
* **流水**：每只动物一条 `animal_log`，幂等键 `animals-feed:<op_time>:<animal_id>`。

命令清单
--------
    python feed_lover_animals.py                     # 只读：各栏动物状态 + 饲料库存 + 可喂清单
    python feed_lover_animals.py --refresh           # 先取一份最新快照再看
    python feed_lover_animals.py --all               # dry-run：算好请求（不发）
    python feed_lover_animals.py --all --send        # 真发
    python feed_lover_animals.py --yard-id 9362689331 --send
    python feed_lover_animals.py --apply-response data/responses/animals-feed-*.resp.txt
    python feed_lover_animals.py --selftest          # 离线自检（不发包）
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lover_journal as journal  # noqa: E402  （操作日志）
import catalog  # noqa: E402
import credentials  # noqa: E402
import factory_lover as fl  # noqa: E402  （自动喂养缺饲料时去饲料厂排产/收成品）
import plant_lover_crops as pl  # noqa: E402  （玩家等级：排产要看解锁等级）
import quantity as qty  # noqa: E402  （需求量 / 现有量 / 正在生产量的唯一口径）
from lover_api import (  # noqa: E402
    boxed, build_request_text, build_signed_body, post_raw, signing_payload,
)

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
OUT_DIR = paths.RESPONSES_DIR

ENDPOINT = "animals/feed"
ENDPOINT_PATH = "/v1/game/farm/animals/feed"
ENDPOINT_HARVEST = "animals/harvest"
ENDPOINT_HARVEST_PATH = "/v1/game/farm/animals/harvest"
MSG_ANIMAL_FEED = 7            # ANIMAL_FEED
MSG_ANIMAL_HARVEST = 8         # ANIMAL_HARVEST（收产物）
MSG_ANIMAL_ADD = 13            # ANIMAL_ADD
MSG_ANIMAL_RIPENING = 94       # ANIMAL_RIPENING
MSG_WAREHOUSE_CHANGE = 102     # WAREHOUSE_CHANGE（喂养看 items_cost，收获看 items_inc）
MSG_EXP_CHANGE = 103           # 经验增量（收获会给 exp_inc）

PRODUCT_STATUS_DEFAULT = 0     # bundle `PRODUCT_STATUS { DEFAULT: 0, FINISH: 1 }`
PRODUCT_STATUS_FINISH = 1
TEMP_TIME = -1                 # 从未喂过的 last_feed_time 哨兵（bundle TEMP_TIME = -1）
LAST_INTERVAL = 0              # yards_info[].animals[].last_interval 恒为 0（bundle APIFeed）
FEED_CATEGORY = 2              # 响应 items_cost 里的 category（饲料/产物类）
PRODUCT_CATEGORY = 2           # 收获产物进的是货仓（category=2）

DEFAULT_MAX_ANIMALS = 60       # 单次最多喂几只
DEFAULT_MAX_HARVEST_ANIMALS = 60   # 单次最多收几只
DEFAULT_MAX_BATCHES = 4        # 单次最多发几条请求（一条 = 一个物种/产物）
DEFAULT_DELAY = 2.0
DEFAULT_TIMEOUT = 20.0
SOURCE_PREFIX = "animals-feed"
SOURCE_PREFIX_HARVEST = "animals-harvest"

# 动物状态（口径见模块 docstring 的表）
ST_IDLE = "idle"
ST_PRODUCING = "producing"
ST_READY = "ready"
ST_STALE = "stale"
ST_UNKNOWN = "unknown"
STATE_LABELS = {ST_IDLE: "空闲·可喂", ST_PRODUCING: "生产中", ST_READY: "有产物待收",
                ST_STALE: "待收（已到点）", ST_UNKNOWN: "未知"}


# ============================================================================
# 一、配置链：栏 → 物种 → 产物 → 饲料（全部来自 data/catalog/farm_catalog_full.json）
# ============================================================================

def _raw(item_id: object) -> dict:
    """配置表里的 `raw_config`（拿不到的返回空 dict，绝不抛）。"""
    entry = catalog.get_catalog().entry(item_id)
    return dict((entry or {}).get("raw_config") or {})


def name_of(item_id: object) -> str:
    """道具/建筑的中文名（配置表没译好就给空串，调用方自己兜底）。"""
    return catalog.get_catalog().name(item_id)


def label_of(item_id: object, fallback: str = "") -> str:
    name = name_of(item_id)
    return f"{item_id} {name}" if name else f"{item_id} {fallback}".strip()


def animal_config(animal_item_id: object) -> dict:
    """**物种**配置 → `{item_id, name, product_id, product_name, feed_id, feed_name,
    feed_count, time_produce_ms, level_unlock}`。

    链路（与客户端 `feedAnimal()` 的算式一致）：
        animal.animal_item_id 是**产物** ID；产物配置的 `material[0]` 就是**饲料**。
    """
    try:
        key = int(animal_item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    raw = _raw(key)
    if not raw or int(raw.get("type") or 0) != 104:
        return {}
    product_id = int(raw.get("animal_item_id") or 0) or None
    product_raw = _raw(product_id) if product_id else {}
    material = list(product_raw.get("material") or [])
    feed = material[0] if material else {}
    try:
        produce_s = float(product_raw.get("time_produce") or 0)
    except (TypeError, ValueError):
        produce_s = 0.0
    return {
        "item_id": key,
        "name": name_of(key),
        "product_id": product_id,
        "product_name": name_of(product_id) if product_id else "",
        "feed_id": int(feed.get("id") or 0) or None,
        "feed_name": name_of(feed.get("id")) if feed.get("id") else "",
        "feed_count": int(feed.get("count") or 0) or 1,
        "time_produce_ms": int(produce_s * 1000),
        "level_unlock": raw.get("level_unlock"),
    }


def yard_config(yard_item_id: object) -> dict:
    """**栏**配置 → `{item_id, name, animal_item_id, animal_name, capacity}`。"""
    try:
        key = int(yard_item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    raw = _raw(key)
    if not raw or int(raw.get("type") or 0) != 103:
        return {}
    species = int(raw.get("animal_item_id") or 0) or None
    return {
        "item_id": key,
        "name": name_of(key),
        "animal_item_id": species,
        "animal_name": name_of(species) if species else "",
        "capacity": int(raw.get("capacity") or 0) or None,
    }


def feed_stock(store, feed_id: object, *, category: int = FEED_CATEGORY) -> int | None:
    """仓库里某饲料的现有量（没这一行 = 0）。"""
    if store is None or feed_id is None:
        return None
    rows = store.table_rows("farm_warehouse_item", where={"category": category,
                                                          "item_id": int(feed_id)})
    if not rows:
        return 0
    return int(rows[0].get("count") or 0)


# ============================================================================
# 二、状态判定与选动物（本地，不发包）
# ============================================================================

def animal_state(row: dict, *, now_ms: int | None = None) -> str:
    """客户端同款状态判定（bundle `getStatus()` + `checkFeedState()`）。

        product_status == 1                        → ready   （有产物待收）
        last_feed_time < 0（TEMP_TIME=-1）         → idle    （空闲，可喂）
        last_feed_time + time_produce <= now       → stale   （已过期但服务端还没标 FINISH）
        否则                                        → producing（正在生产中）
    """
    cfg = animal_config(row.get("animal_item_id"))
    if not cfg or not cfg.get("product_id"):
        return ST_UNKNOWN
    try:
        status = int(row.get("product_status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status == PRODUCT_STATUS_FINISH:
        return ST_READY
    try:
        last_feed = int(row.get("last_feed_time"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        last_feed = TEMP_TIME
    if last_feed < 0:
        return ST_IDLE
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    produce = int(cfg.get("time_produce_ms") or 0)
    if produce and last_feed + produce <= now:
        return ST_STALE
    return ST_PRODUCING


def animal_rows(store, snapshot_id: int | None = None) -> tuple[list[dict], list[dict]]:
    """快照里的（栏行, 动物行）；动物行会带上所属栏的道具 ID 与坐标。

    **这是养殖页唯一的数据入口**：兽栏卡片、动物明细、逐栏操作三处都从这里取数，
    所以三处的「几栏 / 几只」永远相等 —— 它们不再是「一份报文 + 一份库表」的混合体。
    默认取当前快照（含写操作回写后的最新值）。
    """
    yards = store.table_rows("farm_yard", snapshot_id)
    animals = store.table_rows("farm_yard_animal", snapshot_id)
    by_yard = {int(y["id"]): y for y in yards if y.get("id") is not None}
    out = []
    for animal in animals:
        yard = by_yard.get(int(animal.get("yard_id") or 0)) or {}
        out.append({**animal, "yard_item_id": animal.get("yard_item_id") or yard.get("item_id"),
                    "yard_x": yard.get("x"), "yard_y": yard.get("y")})
    return yards, out


def animal_due_ms(animal: dict, *, base_ms: int | None = None) -> int | None:
    """这只动物**什么时候出产物**（绝对毫秒）→ `None` = 空闲（没有倒计时）。

    口径与 `animal_state()` 严格同源，按优先级：

    1. `product_status == 1`（服务端已标完成）→ `0`（就是现在）；
    2. `last_feed_time < 0`（`TEMP_TIME=-1`，没喂过）→ `None` —— **空闲**。这一条最要紧：
       空闲动物的 `left_time` 是服务端残留的垃圾值（实测有 -2242071481、也有 +2011956），
       拿它当剩余时间会算出「可收取」或「还剩 20 天」，与「可喂」完全相反；
    3. `last_feed_time + 配置 time_produce`（正常在产）；
    4. 配置缺失时才退回 `报文时刻 + left_time`（`left_time` 是**采集那一刻**的剩余量，
       必须配上报文时刻才能换算成绝对时刻，否则越读越旧）。
    """
    cfg = animal_config(animal.get("animal_item_id"))
    if not cfg or not cfg.get("product_id"):
        return None
    try:
        status = int(animal.get("product_status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status == PRODUCT_STATUS_FINISH:
        return 0
    try:
        last_feed = int(animal.get("last_feed_time"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        last_feed = TEMP_TIME
    if last_feed < 0:
        return None
    produce = int(cfg.get("time_produce_ms") or 0)
    if produce:
        return last_feed + produce
    left = animal.get("left_time")
    try:
        left = int(left)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return (int(base_ms) + left) if base_ms is not None else None


def animal_left_ms(animal: dict, *, now_ms: int | None = None,
                   base_ms: int | None = None) -> int | None:
    """还剩多久出产物（毫秒）：`None` = 空闲，`0` = 现在就能收。"""
    due = animal_due_ms(animal, base_ms=base_ms)
    if due is None:
        return None
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    return max(0, int(due - now))


def animal_status_text(animal: dict, *, now_ms: int | None = None,
                       base_ms: int | None = None) -> str:
    """状态文案（三处共用同一句话）：`可收取` / `可收取（已到期）` / `生产中 · 剩 12 分` / `空闲`。"""
    state = animal_state(animal, now_ms=now_ms)
    if state == ST_READY:
        return "可收取"
    if state == ST_STALE:
        return "可收取（已到期）"
    if state == ST_IDLE:
        return "空闲"
    if state == ST_PRODUCING:
        left = animal_left_ms(animal, now_ms=now_ms, base_ms=base_ms)
        return f"生产中 · 剩 {human_ms(left)}" if left else "生产中"
    return "未知（缺配置）"


def yard_groups(yards: list[dict], animals: list[dict], *, now_ms: int | None = None,
                base_ms: int | None = None) -> list[dict]:
    """栏 + 动物 → **一份**分组结果（兽栏卡片 / 动物明细 / 逐栏操作都吃它）。

    每项：`{yard, animals, states, ready, idle, producing, capacity, total}`
    —— `animals` 里每只都预置了 `state` / `left_ms` / `status`，三处渲染不会再各算一遍。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    by_yard: dict[int, list[dict]] = {}
    for animal in animals:
        by_yard.setdefault(int(animal.get("yard_id") or 0), []).append(animal)
    out = []
    for yard in sorted(yards, key=lambda y: int(y.get("id") or 0)):
        yard_id = int(yard.get("id") or 0)
        items = []
        for animal in by_yard.get(yard_id, []):
            state = animal_state(animal, now_ms=now)
            items.append({**animal, "state": state,
                          "left_ms": animal_left_ms(animal, now_ms=now, base_ms=base_ms),
                          "status": animal_status_text(animal, now_ms=now, base_ms=base_ms)})
        states: dict[str, int] = {}
        for item in items:
            states[item["state"]] = states.get(item["state"], 0) + 1
        out.append({
            "yard": yard, "yard_id": yard_id, "animals": items, "states": states,
            "ready": [a for a in items if a["state"] in (ST_READY, ST_STALE)],
            "idle": [a for a in items if a["state"] == ST_IDLE],
            "producing": [a for a in items if a["state"] == ST_PRODUCING],
            "stale": [a for a in items if a["state"] == ST_STALE],
            "total": len(items),
            "capacity": yard_config(yard.get("item_id")).get("capacity"),
        })
    return out


def pick_animals(animals: list[dict], *, yard_ids: tuple[str, ...] = (),
                 animal_ids: tuple[str, ...] = (), all_idle: bool = False,
                 max_animals: int = DEFAULT_MAX_ANIMALS,
                 now_ms: int | None = None) -> tuple[list[dict], list[str]]:
    """挑出**可喂**（`idle`）的动物 → `(选中的动物行, 说明)`。

    不给 `--yard-id/--animal-id` 且不开 `--all` 时**一只都不挑**（宁可什么都不做，
    也不擅自替用户喂掉饲料）。非 `idle` 的动物一律跳过并写明原因。
    """
    notes: list[str] = []
    want_yards = {str(x) for x in yard_ids}
    want_animals = {str(x) for x in animal_ids}
    explicit = bool(want_yards or want_animals) or all_idle
    picked: list[dict] = []
    skipped: dict[str, int] = {}
    for animal in animals:
        if want_animals and str(animal.get("animal_id")) not in want_animals:
            continue
        if want_yards and str(animal.get("yard_id")) not in want_yards:
            continue
        state = animal_state(animal, now_ms=now_ms)
        if state != ST_IDLE:
            skipped[state] = skipped.get(state, 0) + 1
            if want_animals:
                notes.append(f"动物 {animal.get('animal_id')} 现在「{STATE_LABELS.get(state, state)}」，"
                             f"不喂（{'该去收产物' if state in (ST_READY, ST_STALE) else '等它产出'}）")
            continue
        picked.append(animal)
    if not explicit:
        return [], ["没有指定 --yard-id / --animal-id，也没开 --all：本次不挑任何动物"
                    "（喂养要花饲料，不擅自决定）"]
    if len(picked) > max_animals:
        notes.append(f"可喂 {len(picked)} 只，超过单次上限 {max_animals}，只喂前 {max_animals} 只"
                     "（剩下的再跑一次，或调大 --max-animals）")
        picked = picked[:max_animals]
    for state, count in sorted(skipped.items()):
        notes.append(f"跳过 {count} 只「{STATE_LABELS.get(state, state)}」的动物")
    return picked, notes


def group_by_product(picked: list[dict], *, max_batches: int = DEFAULT_MAX_BATCHES
                     ) -> tuple[list["Plan"], list[str]]:
    """按**物种/产物**分桶 → 每个桶一条请求（一条请求只能一个 `item_id`）。

    这是本脚本最要紧的一条纪律：#22374 证明服务端扣的是「item_id 对应产物的 material[0]」，
    所以**绝不允许**把不同物种塞进同一条请求（那样服务端只能按一种饲料扣，语义就错乱了）。
    """
    notes: list[str] = []
    buckets: dict[int, list[dict]] = {}
    for animal in picked:
        cfg = animal_config(animal.get("animal_item_id"))
        product_id = cfg.get("product_id")
        if not product_id:
            notes.append(f"动物 {animal.get('animal_id')}（物种 {animal.get('animal_item_id')}）"
                         "在配置表里查不到产物 —— 跳过（宁可少喂，也不发语义不明的请求）")
            continue
        buckets.setdefault(int(product_id), []).append(animal)
    plans: list[Plan] = []
    for product_id in sorted(buckets):
        species = {int(a.get("animal_item_id") or 0) for a in buckets[product_id]}
        if len(species) > 1:
            # 理论上到不了这里（产物 ID 唯一对应一个物种），留着当护栏
            notes.append(f"产物 {product_id} 下出现了多个物种 {sorted(species)} —— "
                         "这条请求不发（混品种 = 饲料语义错乱）")
            continue
        plans.append(Plan(product_id=product_id, animals_rows=buckets[product_id]))
    if len(plans) > max_batches:
        # ⚠ 曾经写成 `plans[:_]`（想写「前 max_batches 条」）—— 真库里动物一多
        # （> 默认批次上限）就抛 NameError，整条养殖预演直接失败。2026-10-19 修。
        kept = plans[:max_batches]
        notes.append(f"要喂 {sum(p.count for p in kept)} 只、" f"{len(plans)} 个物种，"
                     f"超过单次上限 {max_batches} 条请求：只发前 {max_batches} 条，"
                     "剩下的再跑一次（或调大 --max-batches）")
        plans = kept
    return plans, notes


# ============================================================================
# 三、请求拼装 / 自洽校验 / 发送
# ============================================================================

def yards_info_payload(animals: list[dict]) -> str:
    """构造 `yards_info`（**紧凑 JSON 字符串**，键顺序与设备端一致）。

    * `yard_id` 是**字符串** —— 设备端 `sendAnimalsFeed()` 拿对象键聚合，键只能是字符串；
    * `animals[].last_interval` 恒为 0（bundle `APIFeed` 里写死）；
    * 同一栏内按 `animal_id` 升序，保证同一批数据两次生成的报文逐字节一致（便于比对）。
    """
    grouped: dict[int, list[int]] = {}
    for animal in animals:
        yard_id = int(animal.get("yard_id") or 0)
        grouped.setdefault(yard_id, []).append(int(animal.get("animal_id") or 0))
    payload = [{"yard_id": str(yard_id),
                "animals": [{"id": aid, "last_interval": LAST_INTERVAL}
                            for aid in sorted(grouped[yard_id])]}
               for yard_id in sorted(grouped)]
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def harvest_yards_info(animals: list[dict]) -> str:
    """构造收获用的 `yards_info` —— ⚠ **和喂养不是同一个形态**。

    抓包 #21464（`POST /v1/game/farm/animals/harvest`）实证：

        item_id=202001
        &yards_info=[{"yard_id":"9362689331","animals":[185673946,186424885,186424886]}]

    即 `animals` 是**裸 ID 数组**（喂养那边是 `[{id, last_interval}]` 对象数组），
    也别无脑套用喂养的构造器。`yard_id` 同样是**字符串**（客户端拿对象键当 id）。
    """
    grouped: dict[int, list[int]] = {}
    for animal in animals:
        yard_id = int(animal.get("yard_id") or 0)
        grouped.setdefault(yard_id, []).append(int(animal.get("animal_id") or 0))
    payload = [{"yard_id": str(yard_id), "animals": sorted(grouped[yard_id])}
               for yard_id in sorted(grouped)]
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def is_harvestable(animal: dict, *, now_ms: int | None = None) -> bool:
    """这只动物现在能不能收产物。

    口径与客户端一致：`product_status == FINISH`（服务端已标完成），或
    `last_feed_time + time_produce <= now`（时间已到、服务端还没标）——
    后者就是本项目里的 `ST_STALE`（**对动物而言「过期」= 可以收**，产物不会烂掉）。
    """
    return animal_state(animal, now_ms=now_ms) in (ST_READY, ST_STALE)


def pick_harvestable(animals: list[dict], *, yard_ids: tuple[str, ...] = (),
                     animal_ids: tuple[str, ...] = (), all_ready: bool = False,
                     max_animals: int = DEFAULT_MAX_HARVEST_ANIMALS,
                     now_ms: int | None = None) -> tuple[list[dict], list[str]]:
    """挑出**可收**（有产物待收）的动物 → `(选中的动物行, 说明)`。

    与喂养相反，收获**不花任何资源**，所以默认就是「能收的全收」；
    但仍给 `yard_ids` / `animal_ids` 两个收窄条件（界面上的「收这座栏」）。
    """
    notes: list[str] = []
    want_yards = {str(x) for x in yard_ids}
    want_animals = {str(x) for x in animal_ids}
    picked: list[dict] = []
    skipped: dict[str, int] = {}
    for animal in animals:
        if want_animals and str(animal.get("animal_id")) not in want_animals:
            continue
        if want_yards and str(animal.get("yard_id")) not in want_yards:
            continue
        state = animal_state(animal, now_ms=now_ms)
        if state not in (ST_READY, ST_STALE):
            skipped[state] = skipped.get(state, 0) + 1
            continue
        picked.append(animal)
    if len(picked) > max_animals:
        notes.append(f"可收 {len(picked)} 只，超过单次上限 {max_animals}，只收前 {max_animals} 只"
                     "（剩下的再跑一次，或调大上限）")
        picked = picked[:max_animals]
    for state, count in sorted(skipped.items()):
        notes.append(f"跳过 {count} 只「{STATE_LABELS.get(state, state)}」的动物（还没产物可收）")
    return picked, notes


@dataclass
class HarvestPlan:
    """一条将要发出的收获请求 = 一个产物（`item_id`）+ 若干栏里的若干只动物。

    与 `Plan` 的唯一区别是**不发饲料**：没有 `feed_need`、`describe()` 也不提饲料。
    单独建类是为了避免「收获流程里出现喂料字段」这种看起来像 bug 的复用。
    """

    product_id: int
    animals_rows: list[dict] = field(default_factory=list)

    @property
    def species_id(self) -> int | None:
        return int(self.animals_rows[0].get("animal_item_id") or 0) if self.animals_rows else None

    @property
    def cfg(self) -> dict:
        return animal_config(self.species_id)

    @property
    def ids(self) -> list[int]:
        return [int(a.get("animal_id") or 0) for a in self.animals_rows]

    @property
    def count(self) -> int:
        return len(self.animals_rows)

    def yards(self) -> list[int]:
        return sorted({int(a.get("yard_id") or 0) for a in self.animals_rows})

    def describe(self) -> str:
        cfg = self.cfg
        yards = ", ".join(str(y) for y in self.yards()[:4]) + (" …" if len(self.yards()) > 4 else "")
        return (f"{cfg.get('name') or self.species_id} → 收产物 {self.product_id} "
                f"{cfg.get('product_name') or ''} ｜ {self.count} 只 ｜ 栏 {yards} ｜ 动物 "
                f"{', '.join(str(x) for x in self.ids[:8])}{' …' if self.count > 8 else ''}")


def warehouse_capacity(store, category: int = PRODUCT_CATEGORY) -> int | None:
    """仓库容量（`crops_capacity` / `goods_capacity`）。

    `Store.scalars()` 是**按段分组**的 `{seg: {...}}`，必须拍平再取，否则永远取不到。
    """
    scalars: dict = {}
    if store is not None:
        try:
            for segment in (store.scalars() or {}).values():
                scalars.update(segment or {})
        except Exception:  # noqa: BLE001 —— 老库/半截数据不该拦着收货
            return None
    key = "crops_capacity" if category == 1 else "goods_capacity"
    try:
        return int(scalars[key])
    except (KeyError, TypeError, ValueError):
        return None


def warehouse_used(store, category: int = PRODUCT_CATEGORY) -> int | None:
    """仓库已占格数（按该分类下所有物品的 count 求和）。"""
    if store is None:
        return None
    total = 0
    try:
        for row in store.table_rows("farm_warehouse_item", where={"category": category}):
            total += int(row.get("count") or 0)
    except Exception:  # noqa: BLE001
        return None
    return total


def harvest_precheck(plan: HarvestPlan, *, animals: list[dict], yards: list[dict], store,
                     base_ms: int | None = None,
                     now_ms: int | None = None) -> list[str]:
    """收货前的本地校验（只读库 + 配置表）。

    ⚠ 客户端的 `doAnimalCollect` 有 `barn_full` / `storage_full` 守卫 —— 仓库满时
    它**根本不发请求**，只弹「仓库容量不足」。我们照做：容量不够就一条都不发，
    免得服务端受理一半（收了几只、剩下的产物直接丢）。
    """
    problems: list[str] = []
    cfg = plan.cfg
    if not cfg:
        problems.append(f"物种 {plan.species_id} 在配置表里没有动物配置（type=104）—— 不发")
        return problems
    if cfg.get("product_id") != plan.product_id:
        problems.append(f"产物对不上：请求要发 {plan.product_id}，而物种 {plan.species_id} "
                        f"的产物是 {cfg.get('product_id')} —— 不发")
    yard_by_id = {int(y["id"]): y for y in yards if y.get("id") is not None}
    for animal in plan.animals_rows:
        animal_id = animal.get("animal_id")
        yard_id = int(animal.get("yard_id") or 0)
        yard = yard_by_id.get(yard_id)
        if yard is None:
            problems.append(f"动物 {animal_id} 所属栏 {yard_id} 不在当前快照里 —— 不发")
            continue
        yard_cfg = yard_config(yard.get("item_id"))
        if yard_cfg.get("animal_item_id") != int(cfg.get("item_id") or 0):
            problems.append(f"栏 {yard_id}（{yard_cfg.get('name') or yard.get('item_id')}）"
                            f"只能养 {yard_cfg.get('animal_item_id')}，而动物 {animal_id} 是 "
                            f"{cfg.get('item_id')} {cfg.get('name')} —— 不发（串栏）")
        if not is_harvestable(animal, now_ms=now_ms):
            problems.append(f"动物 {animal_id} 现在"
                            f"「{STATE_LABELS.get(animal_state(animal, now_ms=now_ms), '?')}」，"
                            "没有产物可收 —— 不发（收了个空气回来）")
    # 仓库容量：**不在这里判死刑**。
    # 2026-10-18 实测：本地按「件数」算 75/75，硬拦下所有收货；可服务端照样受理，
    # 货仓一路收到 77/75 也没回 20007 —— 说明 `goods_capacity=75` 不是件数上限
    # （仓库按格子/种类算，当前才 21 种）。硬拦的代价是自锁死循环：
    # 仓「满」→ 收不了产物 → 动物永远待收 → 饲料吃不掉继续占仓 → 仓永远满。
    # 所以容量交给服务端裁决：这里只出提示（`capacity_hint`），真有 20007 再退避。
    if base_ms:
        days = (time.time() * 1000 - base_ms) / 86400000
        if days > 1:
            problems.append(f"当前快照已是 {days:.1f} 天前的 —— 先取最新数据再收")
    return problems


def capacity_hint(plan: HarvestPlan, *, store) -> str | None:
    """货仓快满时的**软提示**（不阻塞请求）。"""
    cap = warehouse_capacity(store, PRODUCT_CATEGORY)
    used = warehouse_used(store, PRODUCT_CATEGORY)
    if cap and used is not None and used + plan.count > cap:
        return (f"货仓按件数已占 {used}/{cap}，这批 {plan.count} 份可能放不下 —— "
                "仍按服务端为准（回 20007 再退避）；腾空间请出售或消耗")
    return None


@dataclass
class Plan:
    """一条将要发出的喂养请求 = 一个物种（产物 ID）+ 若干栏里的若干只动物。"""

    product_id: int                     # 请求里的 item_id（**动物产物**，如 202001 鸡蛋）
    animals_rows: list[dict] = field(default_factory=list)

    @property
    def species_id(self) -> int | None:
        return int(self.animals_rows[0].get("animal_item_id") or 0) if self.animals_rows else None

    @property
    def cfg(self) -> dict:
        return animal_config(self.species_id)

    @property
    def animals(self) -> list[dict]:
        return list(self.animals_rows)

    @property
    def ids(self) -> list[int]:
        return [int(a.get("animal_id") or 0) for a in self.animals_rows]

    @property
    def count(self) -> int:
        return len(self.animals_rows)

    @property
    def feed_id(self) -> int | None:
        return self.cfg.get("feed_id")

    @property
    def feed_need(self) -> int:
        """这一批要消耗的饲料份数（每只 `material[0].count`）。"""
        return int(self.cfg.get("feed_count") or 1) * self.count

    def yards(self) -> list[int]:
        return sorted({int(a.get("yard_id") or 0) for a in self.animals_rows})

    def describe(self) -> str:
        cfg = self.cfg
        yards = ", ".join(str(y) for y in self.yards()[:4]) + (" …" if len(self.yards()) > 4 else "")
        return (f"{cfg.get('name') or self.species_id} → 产物 {self.product_id} "
                f"{cfg.get('product_name') or ''} ｜ {self.count} 只"
                f"（每只吃 {cfg.get('feed_count')} × {cfg.get('feed_id')} "
                f"{cfg.get('feed_name') or ''}，共 {self.feed_need} 份；"
                f"产出 {human_ms(cfg.get('time_produce_ms'))}）"
                f" ｜ 栏 {yards} ｜ 动物 {', '.join(str(x) for x in self.ids[:8])}"
                f"{' …' if self.count > 8 else ''}")


@dataclass
class Batch:
    """一条将要发出的请求（dry-run 也照算，含新 ts 与签名）。

    `endpoint` / `prefix` 让同一个类同时承载「喂养」与「收获」：
    签名按 endpoint 的路径算，落盘文件名按 prefix 区分（`animals-feed-…` / `animals-harvest-…`）。
    """

    plan: Plan | HarvestPlan
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str          # access_token 已打码，只用于屏幕展示
    endpoint: str = ENDPOINT
    prefix: str = SOURCE_PREFIX

    @property
    def stem(self) -> str:
        return f"{self.prefix}-{self.ts}-{self.plan.product_id}"


def human_ms(value: object) -> str:
    """毫秒 → 人话（`2 分`、`1 时 5 分`、`已过 3 小时`）。"""
    try:
        total = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "未知"
    if total is None:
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


def precheck(plan: Plan, *, animals: list[dict], yards: list[dict], store,
             base_ms: int | None = None, feed_have: int | None = None,
             quantity=None) -> list[str]:
    """发包前的**本地校验**（只读本地库 + 配置表，不发任何请求）。

    这是「请求不带饲料」这个坑的正面解法：把饲料需求、品种一致性、栏容量、库存 全在本地算清，
    不满足就一条都不发。返回问题清单（空 = 放行）。

    饲料这一项的**三量口径**（`quantity.py`）：

    * `stock` / `feed_have` 是**现有量**（`feed_have` 额外含「本轮先收进来的」）；
    * `quantity` 给到时，拒绝理由会带上**在产量**并说清「是该等还是该生产」——
      现有不够但在产能补上时，不要去饲料厂重复排产，等下一轮收进来即可；
    * 判定本身仍只看现有：在产的饲料没入库，喂不了。
    """
    problems: list[str] = []
    cfg = plan.cfg
    if not cfg:
        problems.append(f"物种 {plan.species_id} 在配置表里没有动物配置（type=104）—— 不发")
        return problems
    if cfg.get("product_id") != plan.product_id:
        problems.append(f"产物对不上：请求要发 {plan.product_id}，而物种 {plan.species_id} "
                        f"的产物是 {cfg.get('product_id')} —— 不发（会扣错饲料）")
    if not cfg.get("feed_id"):
        problems.append(f"物种 {plan.species_id} 的产物 {cfg.get('product_id')} 配置里没有 "
                        "material（查不出该喂什么饲料）—— 不发")
        return problems

    yard_by_id = {int(y["id"]): y for y in yards if y.get("id") is not None}
    all_by_yard: dict[int, int] = {}
    for animal in animals:
        all_by_yard[int(animal.get("yard_id") or 0)] = all_by_yard.get(int(animal.get("yard_id") or 0), 0) + 1

    for animal in plan.animals_rows:
        animal_id = animal.get("animal_id")
        yard_id = int(animal.get("yard_id") or 0)
        yard = yard_by_id.get(yard_id)
        if yard is None:
            problems.append(f"动物 {animal_id} 所属栏 {yard_id} 不在当前快照里 —— 不发")
            continue
        yard_cfg = yard_config(yard.get("item_id"))
        species = int(cfg.get("item_id") or 0)
        if yard_cfg.get("animal_item_id") != species:
            problems.append(f"栏 {yard_id}（{yard_cfg.get('name') or yard.get('item_id')}）"
                            f"只能养 {yard_cfg.get('animal_item_id')} "
                            f"{yard_cfg.get('animal_name') or ''}，而动物 {animal_id} 是 "
                            f"{species} {cfg.get('name')} —— 不发（串栏）")
        capacity = yard_cfg.get("capacity")
        if capacity and all_by_yard.get(yard_id, 0) > capacity:
            problems.append(f"栏 {yard_id} 里有 {all_by_yard.get(yard_id)} 只 > 配置容量 {capacity} —— "
                            "先核对快照（可能数据脏了），本次不发")
        if int(animal.get("animal_item_id") or 0) != species:
            problems.append(f"动物 {animal_id} 的物种 {animal.get('animal_item_id')} 与本病请求的 "
                            f"{species} 不一致 —— 不发")

    # 饲料库存：本地算「需要多少」 vs 仓库「有多少」
    # `feed_have` 给「自动喂养」用：那时本轮会先收饲料厂的成品，库里还没有这几份，
    # 直接把「现有 + 本轮会收进来的」传进来，否则校验会把整轮卡成「饲料不够」。
    stock = feed_stock(store, plan.feed_id) if feed_have is None else int(feed_have)
    need = plan.feed_need
    if stock is None:
        problems.append("没有可用数据库，查不了饲料库存 —— 不发（喂养必须能对账）")
    elif stock < need:
        # 三量说清：现有（本轮能用的）够不够、在产还有多少、到底该等还是该生产
        extra = ""
        if quantity is not None and int(getattr(quantity, "producing", 0) or 0) > 0:
            if getattr(quantity, "short", 0) <= 0:
                extra = (f"。另有 {quantity.producing} 份在产（{quantity.pots} 锅）还没到货 —— "
                         f"到货后就够，等下一轮再喂，**别去重复排产**")
            else:
                extra = (f"。另有 {quantity.producing} 份在产（{quantity.pots} 锅），"
                         f"扣掉在产仍差 {quantity.short} 份")
        problems.append(f"饲料不够：{cfg.get('feed_name') or plan.feed_id}（{plan.feed_id}）"
                        f"现有 {stock} 份，这批 {plan.count} 只要 {need} 份 —— "
                        f"差 {need - stock} 份{extra or '。先去饲料厂生产/收进仓库，本次不发'}")
    # 配置表推算 vs（若有）历史实扣，只在数量上给个提醒
    if base_ms:
        days = (time.time() * 1000 - base_ms) / 86400000
        if days > 1:
            problems.append(f"当前快照已是 {days:.1f} 天前的 —— 先 --refresh 取最新数据再喂")
    return problems


def plan_batch(plan: Plan, token: str | None = None, fv: str | None = None) -> Batch:
    """**不发包**，把「将要发出的那一条请求」算清楚（每条新 ts、新签名）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"item_id": plan.product_id, "yards_info": yards_info_payload(plan.animals_rows)}
    body, body_params, ts = build_signed_body(ENDPOINT, params, real_token, used_fv)
    request_text = build_request_text(ENDPOINT, body)
    return Batch(plan=plan, params=params, body=body, ts=ts,
                 signing_payload=signing_payload(ENDPOINT, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)))


def plan_harvest_batch(plan: HarvestPlan, token: str | None = None,
                       fv: str | None = None) -> Batch:
    """**不发包**，把「将要发出的那一条收获请求」算清楚（新 ts、新签名）。

    请求形态照抄抓包 #21464：`item_id`（产物）+ `yards_info`（裸 ID 数组）。
    """
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"item_id": plan.product_id, "yards_info": harvest_yards_info(plan.animals_rows)}
    body, body_params, ts = build_signed_body(ENDPOINT_HARVEST, params, real_token, used_fv)
    request_text = build_request_text(ENDPOINT_HARVEST, body)
    return Batch(plan=plan, params=params, body=body, ts=ts,
                 signing_payload=signing_payload(ENDPOINT_HARVEST, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)),
                 endpoint=ENDPOINT_HARVEST, prefix=SOURCE_PREFIX_HARVEST)


def verify_batch(batch: Batch, token: str | None = None, fv: str | None = None) -> None:
    """发送前的**本地自洽校验**：从 body 反推参数重算签名，必须与 body 里的 sig 一致。

    ⚠ 必须按 `batch.endpoint` 算（路径参与签名）——收获走 `animals/harvest`，
    拿喂养路径去验会永远不自洽。
    """
    body_params = {}
    for chunk in batch.body.split("&"):
        key, _, value = chunk.partition("=")
        body_params[key] = value
    again = signing_payload(batch.endpoint, body_params)
    if again != batch.signing_payload or not batch.body.endswith(f"&sig={body_params['sig']}"):
        raise SystemExit("✗ 内部错误：body 与签名不自洽，已中止（没有发出任何请求）")


def send_batch(batch: Batch, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False) -> tuple[str, str, int, str, Path, Path]:
    """发**一条**请求（不重试），原始报文落盘 → `(请求原文, 响应原文, 状态码, 响应体, 两个路径)`。"""
    request_text, response_text, status, payload = post_raw(batch.endpoint, batch.body,
                                                            timeout, use_proxy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    req_path = OUT_DIR / f"{batch.stem}.req.txt"
    resp_path = OUT_DIR / f"{batch.stem}.resp.txt"
    req_path.write_text(request_text + "\n", encoding="utf-8")
    resp_path.write_text(response_text + "\n", encoding="utf-8")
    # 操作日志：请求/响应正文进 journal/*.jsonl，索引进 op_log（按偏移读，日志再大也不卡）
    kind = "harvest" if batch.endpoint == ENDPOINT_HARVEST else "feed"
    endpoint_path = ENDPOINT_HARVEST_PATH if kind == "harvest" else ENDPOINT_PATH
    journal.record(kind=kind, action=f"{batch.plan.cfg.get('name') or ''} {batch.plan.count} 只",
                   endpoint=endpoint_path,
                   request_text=request_text, response_text=response_text,
                   status=status, payload=payload,
                   req_path=req_path, resp_path=resp_path, note=batch.stem)
    return request_text, response_text, status, payload, req_path, resp_path


# ============================================================================
# 三之二、自动喂养一轮：能喂的先喂，缺饲料就让饲料厂排产（**一锅 3 份**）
# ============================================================================

FEED_FACTORY_ITEM = 105001        # 饲料厂（produced_products = 203001…203005）
FEED_QUANTITY_FALLBACK = 3        # 一锅饲料 = 3 份：配置表 `quantity=3`，用户也明确交代过


def is_feed_factory(item_id: object) -> bool:
    """这座工厂是不是**饲料厂**（105001）。

    2026-10-19 起饲料厂在界面上归「养殖」页（它是养殖的上游，一锅 3 份、一份喂一只），
    工厂页不再列它；`store_policy.plan_fill` 也不再给它排产 —— 饲料缺多少由养殖通道
    按「空闲动物数」算，两边都排会各排一锅、把槽位和原料吃双份。
    """
    try:
        return int(item_id) == FEED_FACTORY_ITEM   # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def feed_units(feed_id: object) -> int:
    """**一锅**产几份饲料（配置表 `quantity`）。

    ⚠ 这是本项目最容易算错的一个数：`factory/produce` 一条请求 = 一锅 = `quantity` 份，
    不是一份。饲料厂实测 `quantity=3`（鸡饲料 2 小麦 + 1 玉米 → 出 3 份，300 秒一锅），
    所以「缺 7 份」要排 `ceil(7/3)=3` 锅，不是 7 锅。

    实现在 `quantity.yield_per()`（三量口径的唯一出处），这里只保留旧名字给调用方用。
    """
    return qty.yield_per(feed_id) or FEED_QUANTITY_FALLBACK


def feed_factory(factories, feed_ids) -> object | None:
    """能产这些饲料的工厂里**最优先的一座**（兼容旧调用；多厂请用 `feed_factories`）。"""
    picked = feed_factories(factories, feed_ids)
    return picked[0] if picked else None


def feed_factories(factories, feed_ids) -> list:
    """**所有**能产这些饲料的工厂，按优先级排好。

    为什么要有这个函数（2026-10-25 用户）：养殖页有两个饲料厂，缺的饲料应该
    **分别在两个厂一起生产**。以前只取一座（`feed_factory`），结果：
    * 第二个厂永远空着，白放着不用；
    * 第一座厂槽位一满，整轮就「排不上」，缺的饲料只能等下一轮（或永远等不到）。

    排序：① 能产所需品种多的优先；② 是 `105001 饲料厂` 再加一档（它的产物就是饲料）；
    ③ 空位多的优先；④ 最后按工厂 id，保证结果稳定（同样的库每次算出同样的顺序）。
    """
    want = {int(x) for x in (feed_ids or []) if x}
    if not want:
        return []
    ranked: list[tuple[int, int, int, object]] = []
    for factory in factories or []:
        products = {int(x) for x in fl.factory_products(factory.item_id)}
        match = products & want
        if not match:
            continue
        bonus = 1 if int(factory.item_id) == FEED_FACTORY_ITEM else 0
        try:
            free = int(factory.free_slots or 0)
        except (TypeError, ValueError):
            free = 0
        ranked.append((-(len(match) + bonus), -free, int(factory.id), factory))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked]


@dataclass
class ProducePlan:
    """一次饲料排产：`batches` 锅，每锅 `yield_per` 份（**不是一份**）。"""

    factory: object                 # factory_lover.Factory
    feed_id: int
    need: int                       # 缺口（份）
    batches: int                    # 要排几锅
    yield_per: int                  # 每锅几份（饲料 = 3）
    material: list[dict] = field(default_factory=list)

    @property
    def total(self) -> int:
        return int(self.batches) * int(self.yield_per)

    def describe(self) -> str:
        mats = "、".join(f"{label_of(m.get('id'))}×{int(m.get('count') or 0) * int(self.batches)}"
                         for m in self.material)
        return (f"{self.factory.name} #{self.factory.id} ← {label_of(self.feed_id)} 排产 "
                f"{self.batches} 锅（每锅 {self.yield_per} 份 → 共 {self.total} 份；"
                f"缺口 {self.need} 份）｜ 原料 {mats or '—'}")


@dataclass
class AutoRound:
    """一轮养殖的完整计划（**不发包**，只算）：收动物产物 → 收饲料厂成品 → 喂 → 缺的排产。"""

    #: **动物产物待收**（`[HarvestPlan]`）。2026-10-18 补：原先这里只有「饲料厂成品」，
    #: 结果 11 只动物产物到点 17 小时没人收 → 货仓里牛奶/鸡蛋永远是 0 →
    #: 订单缺牛奶/鸡蛋时 `plan_production` 只能报「没有能生产的工厂」，整单卡死。
    animal_harvest: list = field(default_factory=list)
    harvest: list = field(default_factory=list)      # 有完工饲料的饲料厂（整厂收）
    feeds: list = field(default_factory=list)        # [Plan]
    produces: list = field(default_factory=list)     # [ProducePlan]
    incoming: dict = field(default_factory=dict)     # {feed_id: 本轮收进来几份}
    quantities: dict = field(default_factory=dict)   # {feed_id: quantity.Quantity} 三量快照
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def requests(self) -> int:
        return (len(self.animal_harvest) + len(self.harvest)
                + len(self.feeds) + len(self.produces))

    @property
    def empty(self) -> bool:
        return not (self.animal_harvest or self.harvest or self.feeds or self.produces)

    def describe(self) -> list[str]:
        lines: list[str] = []
        for plan in self.animal_harvest:
            lines.append(f"先收动物产物：{plan.describe()}")
        for target in self.harvest:
            lines.append(f"先收饲料厂：{target.describe()}")
        for plan in self.feeds:
            lines.append("喂：" + plan.describe())
        for produce in self.produces:
            lines.append("排产：" + produce.describe())
        return lines


def _as_factories(targets) -> list:
    """`factory` 可能是单座（旧调用）或一组（多厂）；统一成列表。"""
    if targets is None:
        return []
    if isinstance(targets, (list, tuple)):
        return [one for one in targets if one is not None]
    return [targets]


def plan_feed_production(shortages: list[dict], factory, store, *,
                         level: int | None = None) -> tuple[list[ProducePlan], list[str]]:
    """把「缺多少份饲料」换算成「排几锅」→ `([ProducePlan], 说明)`。

    `factory` 可以是一座，也可以是**一组**（养殖有两个饲料厂时传一组）：
    缺口会按各厂剩余槽位**分摊到多座厂上一起产**，而不是只往第一座里塞。

    ⚠ `shortages[].missing` 必须是**净缺口**：`需求 − 现有 − 待收 − 在产`
    （由 `plan_auto_round` 用 `quantity.measure().short` 算好）。这里**不再重复扣减**
    在产，否则会双重折扣、该补的补不上。传入「差额」而不是总量，是本函数唯一的约定。

    三重约束（任一不过就少排或排不了，绝不硬发）：
    1. **槽位**：饲料厂 `capacity - 队列`，先收掉完工的槽位也算可用（**每座厂各算各的**）；
    2. **原料**：一锅要 `material[].count` 份谷仓作物，多锅要乘锅数（谷仓是全号共享的池子，
       所以两座厂抢的是同一份原料，扣除必须跨厂累计）；
    3. **等级**：产品 `level_unlock > 玩家等级` 不排（服务端会拒）。
    另外永远不产超过缺口：需求 7 份 → 3 锅（9 份）够用，不会排 7 锅。
    """
    notes: list[str] = []
    if not shortages:
        return [], notes
    targets = _as_factories(factory)
    if not targets:
        return [], ["没有能产饲料的工厂（配置表 produced_products 里找不到这些饲料）—— "
                    "本轮不排产，缺的饲料只能手动去工厂产"]
    want = {int(entry["feed_id"]) for entry in shortages if entry.get("feed_id")}
    # 每座厂的可用槽位：空位 + 已经完工、这一轮会被收掉的槽位；第 3 列记「本轮已排几锅」
    slots: list[list] = []
    for target in targets:
        ready = [p for p in target.ready if int(_num(p.get("item_id")) or 0) in want]
        slots.append([target, max(0, int(target.free_slots)) + len(ready), 0])
    plans: list[ProducePlan] = []
    pool: dict[int, int] = {}                              # 本轮已被别的排产占掉的原料
    for entry in sorted(shortages, key=lambda e: -int(e.get("missing") or 0)):
        feed_id = int(entry.get("feed_id") or 0)
        missing = int(entry.get("missing") or 0)
        if not feed_id or missing <= 0:
            continue
        per = feed_units(feed_id)
        batches = int(math.ceil(missing / float(per)))
        cfg = fl.product_config(feed_id)
        unlock = cfg.get("level_unlock")
        if level is not None and unlock is not None and int(unlock) > int(level):
            notes.append(f"{label_of(feed_id)} 要 Lv{unlock} 才能产，当前 Lv{level} —— 不排产")
            continue
        material = [m for m in (cfg.get("material") or []) if m.get("id")]
        remaining = batches
        assigned: list[tuple[object, int]] = []            # [(工厂, 这一座排几锅)]
        # 缺口**分摊到多座厂**：每轮挑「本厂已排最少锅、空位最多」的那座，只拿
        # `ceil(剩余 / 还有空位的厂数)` 一档 —— 这样两座厂会并行开工，
        # 而不是第一座塞满、第二座干看着（用户 2026-10-25 的原话：
        # 「需要的饲料分别在两个饲料厂一起生产」）。
        while remaining > 0:
            candidates = [row for row in slots if row[1] > 0]
            if not candidates:
                break
            row = min(candidates, key=lambda r: (r[2], -r[1]))
            share = int(math.ceil(remaining / float(len(candidates))))
            affordable = share
            for item in material:
                mid = int(item["id"])
                each = int(item.get("count") or 0)
                if each <= 0:
                    continue
                have = pool.get(mid)
                if have is None:
                    have = fl.warehouse_count(store, mid, category=1) or 0
                affordable = min(affordable, have // each)
            take = max(0, min(share, remaining, affordable, row[1]))
            if take <= 0:
                break
            for item in material:
                mid = int(item["id"])
                base = pool.get(mid)
                if base is None:
                    base = fl.warehouse_count(store, mid, category=1) or 0
                pool[mid] = base - int(item.get("count") or 0) * take
            plans.append(ProducePlan(factory=row[0], feed_id=feed_id, need=missing,
                                     batches=take, yield_per=per, material=material))
            row[1] -= take
            row[2] += take
            remaining -= take
            for index, (one, count) in enumerate(assigned):
                if one is row[0]:
                    assigned[index] = (one, count + take)
                    break
            else:
                assigned.append((row[0], take))
        if not assigned:
            gaps = []
            for item in material:
                mid = int(item["id"])
                each = int(item.get("count") or 0) * batches
                have = pool.get(mid)
                if have is None:
                    have = fl.warehouse_count(store, mid, category=1) or 0
                if each > have:
                    gaps.append(f"{label_of(mid)} 现有 {have}/需 {each}")
            notes.append(f"{label_of(feed_id)} 缺 {missing} 份 → 要 {batches} 锅，"
                         f"但排不上（{'、'.join(gaps) or '谷仓为空'} / 槽位都满了）—— "
                         f"本轮不排，先种/买原料")
            continue
        if len(assigned) > 1:
            detail = "、".join(f"{one.name} #{one.id} {count} 锅" for one, count in assigned)
            notes.append(f"{label_of(feed_id)} 缺 {missing} 份 → {batches} 锅，"
                         f"**分到 {len(assigned)} 座厂一起产**：{detail}")
        if remaining > 0:
            notes.append(f"{label_of(feed_id)} 缺 {missing} 份 → 要 {batches} 锅，"
                         f"本轮只排 {batches - remaining} 锅（槽位/原料限制），剩下的下一轮继续")
    return plans, notes


def split_feed_plan(count: int, per: int, stock) -> tuple[int, int]:
    """按三量把「要喂 count 只」拆成 → `(现在能喂几只, 还该生产几份)`。

    * **能喂几只** = `min(count, usable // per)` —— `usable` = 现有 + 本轮会收进来的；
      **在产不能喂**（还没入库），所以绝不用 `available`；
    * **还该生产几份** = `short` = 需求 − 现有 − 待收 − 在产 —— 已扣在产，
      所以「厂里已经排了 3 锅」时这里恒为 0，不会重复排产。

    两个数一个管「喂」、一个管「产」，混用就是「每轮重复排产」或「排了却喂不上」。
    """
    per = max(1, int(per or 1))
    can = max(0, min(int(count), int(stock.usable) // per))
    return can, int(stock.short)


def trim_to_policy(out: "AutoRound", store) -> None:
    """按**仓库里给这件产物设的上限**截断收获只数（每只产 1 份）。

    2026-10-19 用户要求：「收取只收取到仓库设置的对应产品上限，不要全部收取」。
    `max_count = 0` 表示不限（页面上的「上限 = 0 = 不限」），这类照旧全收；
    设了上限的才按 `上限 − 现有` 算这一轮还能收几只：

    * 还能收 4 只、可收 6 只 → 只收 4 只，其余留在栏里（不收就不会超上限）；
    * 已经到 / 超过上限 → 一只都不收，并在说明里写清楚（**不静默**）；
    * 没有策略行 → 视同不限（不能因为没设策略就把产物闷在栏里）。

    为什么不在这里顺手「超上限就卖」：卖是 `sell` 通道的事，有它自己的开关与流水；
    在收获里偷偷卖会让「今天卖了多少」查不清。这里只负责「不多收」。
    """
    if not out.animal_harvest or store is None:
        return
    try:
        # 局部导入：`store_policy` 也 import factory_lover / quantity，顶层互相 import
        # 会让 CLI 单模块启动先加载半个库；这里只在真要截断时读一次策略表。
        import store_policy as sp

        policies = sp.policies(store)
        stock_now = sp.stock(store) if policies else {}
    except Exception:  # noqa: BLE001 —— 老库 / 没策略表：不拦收货
        return
    if not policies:
        return

    kept: list[HarvestPlan] = []
    notes: list[str] = []
    for plan in out.animal_harvest:
        policy = policies.get(int(plan.product_id))
        cap = int(getattr(policy, "max_count", 0) or 0) if policy is not None else 0
        if cap <= 0:                                   # 没设上限 / 0 = 不限
            kept.append(plan)
            continue
        have = int(stock_now.get(int(plan.product_id), 0))
        room = cap - have
        name = name_of(plan.product_id) or str(plan.product_id)
        if room <= 0:
            notes.append(f"{name} 现有 {have} 份，已经到仓库上限 {cap} —— "
                         f"{plan.count} 只先不收（要收请调高上限或先卖掉一些）")
            continue
        if room < plan.count:
            kept.append(HarvestPlan(product_id=plan.product_id,
                                    animals_rows=list(plan.animals_rows[:room])))
            notes.append(f"{name} 现有 {have}，仓库上限 {cap} → 这轮只收 {room} 只，"
                         f"另外 {plan.count - room} 只留在栏里")
        else:
            kept.append(plan)
    out.animal_harvest = kept
    out.notes += notes


def trim_to_room(out: "AutoRound", store, *, priority: list[int] | None = None) -> None:
    """货仓只剩 N 格 → 这轮**只收 N 只**，别整批作废。

    为什么必须按只数截断（2026-10-18 实测的死锁）：11 只动物产物到点 3 小时，
    货仓 74/75 只空 1 格。原先 `harvest_precheck` 发现「这批 6 份放不下」就把整条
    跳过 → 产物永远收不进来 → 动物永远「待收」不能喂 → 21 份鸡饲料吃不掉继续占货仓
    → 货仓永远满。空 1 格收 1 只、收了就能喂、喂了就腾 1 格，链条才转得起来。

    优先级：`priority` 里给的产物 ID（订单缺的那些）先收 —— 订单缺牛奶时先收牛奶，
    而不是按 item_id 顺序收一堆鸡蛋。同一产物内部按「谁先到点谁先收」。
    """
    if not out.animal_harvest:
        return

    def rank(plan: "HarvestPlan") -> tuple:
        want = list(priority or [])
        hit = want.index(plan.product_id) if plan.product_id in want else len(want)
        return (hit, plan.product_id)

    cap = warehouse_capacity(store, PRODUCT_CATEGORY)
    used = warehouse_used(store, PRODUCT_CATEGORY)
    total = sum(p.count for p in out.animal_harvest)
    if not cap or used is None:
        return
    room = int(cap) - int(used)
    if room >= total:
        return
    if room <= 0:
        # 按件数算「已经满了」，但**不放弃**：服务端实测能收到 77/75（容量按格子算，
        # 当前才 21 种），所以先试收 1 只 —— 真满了服务端回 20007，走软退避。
        first = sorted(out.animal_harvest, key=rank)[0]
        out.animal_harvest = [HarvestPlan(product_id=first.product_id,
                                          animals_rows=list(first.animals_rows[:1]))]
        out.notes.append(
            f"货仓按件数已占 {used}/{cap} —— 先试收 1 只探一下服务端还收不收得下"
            "（容量可能按格子算，不是按件数）；若回 20007 就停下来等你腾空间")
        return

    kept: list[HarvestPlan] = []
    left = room
    for plan in sorted(out.animal_harvest, key=rank):
        if left <= 0:
            break
        take = min(plan.count, left)
        kept.append(HarvestPlan(product_id=plan.product_id,
                                animals_rows=list(plan.animals_rows[:take])))
        left -= take
    got = sum(p.count for p in kept)
    out.animal_harvest = kept
    out.notes.append(f"货仓只剩 {room} 格（{used}/{cap}）—— 这轮只收 {got} 只，"
                     f"其余 {total - got} 只等腾出空间再收（收了才腾得出饲料格子）")


def plan_auto_round(store, *, now_ms: int | None = None,
                    max_animals: int = DEFAULT_MAX_ANIMALS,
                    max_batches: int = DEFAULT_MAX_BATCHES,
                    priority: list[int] | None = None) -> AutoRound:
    """一轮自动喂养要做的四件事（只读库，不发包）：

    0. **收动物产物**：到点的先收（**按仓库上限截断**，见 `trim_to_policy`）；
    1. **收成品**：饲料厂里有完工的饲料 → 先收进仓库（不然产了也进不了谷仓/货仓）；
    2. **喂**：空闲动物**直接喂**，按「现有饲料（含本轮要收进来的）」能喂几只喂几只，
       **一份饲料喂一只**（`material[0].count`，饲料配置实测 = 1）；
    3. **补产**：只对「喂不上的那几只」算缺口 → `ceil(缺口 / 3)` 锅
       （**一锅 3 份**，受槽位/原料/等级约束），不重复排产。

    口径说明（`quantity.py` 的三量模型，**这里最容易错**）：

    * **能喂几只**只看 `usable = 现有 + 本轮会收（完工待收）`；
    * **还要不要排产**看 `short = 需求 − (现有 + 待收 + 在产)` —— **必须扣在产**，
      否则饲料厂刚排了 3 锅，90 秒后又排 3 锅，槽位和谷仓原料全被吃掉；
    * 能喂但饲料不够时**不会**把整批卡住 —— 先喂能喂的，缺的那部分才去排产，
      否则「差 1 份就一只都不喂」在无人值守时等于永远喂不上。
    """
    out = AutoRound()
    if store is None:
        out.problems.append("没有可用数据库：自动喂养要读库存、写回动物状态 —— 不发")
        return out
    _yards, animals = animal_rows(store)

    # 0) **先收动物产物**。这一步必须在「有没有空闲动物」之前：
    #    产物到点后动物既不能喂、又不会自己进仓库，只能靠收。
    #    原先没有这一步 → 11 只动物 stale（已到点）17 小时，货仓里鸡蛋/牛奶还是 0，
    #    订单缺这两样时永远补不上（2026-10-18 实测）。
    ready, rnotes = pick_harvestable(animals, now_ms=now_ms)
    out.notes += rnotes
    if ready:
        groups, gnotes = group_by_product(ready, max_batches=max_batches)
        out.notes += gnotes
        out.animal_harvest = [HarvestPlan(product_id=g.product_id,
                                          animals_rows=list(g.animals_rows))
                              for g in groups]
        by_product: dict[int, int] = {}
        for plan in out.animal_harvest:
            by_product[plan.product_id] = by_product.get(plan.product_id, 0) + plan.count
        detail = "、".join(f"{name_of(pid)}×{cnt}" for pid, cnt in sorted(by_product.items()))
        out.notes.append(f"先收动物产物：{len(ready)} 只（{detail}）—— 收了才进仓库")
        # 先按「这件产物的仓库上限」截断，再按「货仓还剩几格」截断：两个都是硬约束，
        # 取更小的那个。上限为 0（不限）时这段什么都不做。
        trim_to_policy(out, store)
        trim_to_room(out, store, priority=priority)      # 货仓只剩 N 格 → 只收 N 只

    idle, notes = pick_animals(animals, all_idle=True, max_animals=max_animals, now_ms=now_ms)
    out.notes += notes
    if not idle:
        return out
    plans, gnotes = group_by_product(idle, max_batches=max_batches)
    out.notes += gnotes
    feed_ids = {int(p.feed_id) for p in plans if p.feed_id}
    factories = fl.load_factories(store)
    # ★ 所有能产这些饲料的厂（通常就是两座饲料厂）：收成品、排产都按这份清单来，
    #   缺的饲料**分别**排到它们身上一起产（2026-10-25 用户要求）。
    targets = feed_factories(factories, feed_ids)

    # 1) 各饲料厂完工的饲料先收（只收饲料，别的产品一概不碰）
    for target in targets:
        ready = [p for p in target.ready if int(_num(p.get("item_id")) or 0) in feed_ids]
        if not ready:
            continue
        out.harvest.append(target)
        for product in ready:
            feed_id = int(_num(product.get("item_id")) or 0)
            out.incoming[feed_id] = out.incoming.get(feed_id, 0) + feed_units(feed_id)

    # 2) 能喂多少先喂多少；3) 剩下的缺口去排产（缺口已扣在产）
    shortages: list[dict] = []
    for plan in plans:
        feed_id = plan.feed_id
        cfg = plan.cfg
        if not feed_id:
            out.problems.append(f"{cfg.get('name') or plan.species_id} 的产物 {plan.product_id} "
                                "在配置表里查不到饲料（material[0]）—— 这一窝跳过")
            continue
        per = max(1, int(cfg.get("feed_count") or 1))
        # 需求量 = 这批要喂的只数 × 每只份数；现有 / 待收 / 在产 由 quantity 统一量
        stock = qty.measure(feed_id, plan.count * per, store=store, factories=factories,
                            category=FEED_CATEGORY,
                            incoming=int(out.incoming.get(feed_id, 0)))
        out.quantities[feed_id] = stock
        can, missing = split_feed_plan(plan.count, per, stock)   # ← 三量拆分：能喂 / 该产
        if can > 0:
            out.feeds.append(Plan(product_id=plan.product_id,
                                  animals_rows=list(plan.animals_rows[:can])))
        if can >= plan.count:
            continue
        if missing <= 0:
            # 够，但在产还没到货：等下一轮收进来再喂，**绝不重复排产**
            out.notes.append(f"{cfg.get('name') or plan.species_id}：{plan.count - can} 只先不喂 —— "
                             f"{stock.describe(label=label_of(feed_id), need=False)}，到货后再喂")
            continue
        shortages.append({"feed_id": feed_id, "missing": stock.short,
                          "animals": int(math.ceil(stock.short / float(per))),
                          "name": cfg.get("name") or plan.species_id,
                          "quantity": stock})
    if shortages:
        produces, pnotes = plan_feed_production(shortages, targets, store,
                                                level=pl.level_of(store))
        out.produces = produces
        out.notes += pnotes
        for entry in shortages:
            q = entry.get("quantity")
            detail = (q.describe(label=label_of(entry["feed_id"])) if q is not None else
                      f"缺 {label_of(entry['feed_id'])} {entry['missing']} 份")
            out.notes.append(f"{entry['name']}：{entry['animals']} 只没喂上 —— {detail}")
    return out


# ============================================================================
# 四、按响应回写数据库
# ============================================================================

@dataclass
class ApplyReport:
    """一次回写的结果（成功失败都返回，由调用方决定怎么报）。"""

    ok: bool = False
    applied: bool = False
    kind: str = "feed"                                    # "feed" | "harvest"
    product_id: int | None = None
    op_time: int | None = None
    farm_id: str = ""
    animals: list[dict] = field(default_factory=list)     # 每只：animal_id/last_feed_time/left_time
    costs: list[dict] = field(default_factory=list)       # 响应实扣：item_id/count
    gains: list[dict] = field(default_factory=list)       # 响应实增（收获）：item_id/count
    feed_need: int = 0                                    # 配置表推算
    exp_inc: int | None = None
    stock_before: int | None = None
    stock_after: int | None = None
    mutations: list[int] = field(default_factory=list)
    log_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out: list[str] = []
        for entry in self.animals:
            if self.kind == "harvest":
                out.append(f"  动物 {entry['animal_id']} → 已收产物（回到空闲，可再喂）")
            else:
                out.append(f"  动物 {entry['animal_id']} → 已喂（last_feed_time={entry['last_feed_time']}，"
                           f"left_time={entry['left_time']} ≈ {human_ms(entry['left_time'])}）")
        for cost in self.costs:
            out.append(f"  饲料 -{cost['count']} × {cost['item_id']} {name_of(cost['item_id'])}"
                       + (f"（库存 {self.stock_before} → {self.stock_after}）"
                          if self.stock_before is not None and cost.get("item_id") == cost.get("owner")
                          else ""))
        for gain in self.gains:
            out.append(f"  产物 +{gain['count']} × {gain['item_id']} {name_of(gain['item_id'])}"
                       + (f"（库存 {gain.get('before')} → {gain.get('after')}）"
                          if gain.get("before") is not None else ""))
        if self.exp_inc:
            out.append(f"  经验 +{self.exp_inc}")
        out += [f"  · {note}" for note in self.notes]
        out += [f"  ✗ {error}" for error in self.errors]
        return out

    def summary(self) -> str:
        if not self.ok:
            return "✗ 未回写：" + ("；".join(self.errors) or "（原因未知）")
        if not self.applied:
            return "（无需回写）"
        if self.kind == "harvest":
            gained = "、".join(f"{g['item_id']}×{g['count']}" for g in self.gains) or "0"
            return (f"已回写数据库：{len(self.animals)} 只动物产物已收 ｜ 产物 +{gained}"
                    + (f" ｜ 经验 +{self.exp_inc}" if self.exp_inc else "")
                    + f" ｜ mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条")
        feed = "、".join(f"{c['item_id']}×{c['count']}" for c in self.costs) or "0"
        return (f"已回写数据库：{len(self.animals)} 只动物进入生产 ｜ 饲料 -{feed} ｜ "
                f"mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条")


def _num(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_feed_response(doc: object) -> tuple[list[dict], list[dict], int | None, str]:
    """解出喂养响应 → `(已喂动物, 实际扣料, op_time, farm_id)`。

    * `msg_type 7`：`yards[].animals[].{animal_id,last_feed_time}`（**只有这两个字段**，
      没有 product_status —— 客户端也是自己把它置成「生产中」的）；
    * `msg_type 102`：`warehouses[].items_cost[]` = 服务端**实扣**的饲料（#22374 实证：
      请求写 202001，这里扣 203001×6）。
    """
    fed: list[dict] = []
    costs: list[dict] = []
    op_time: int | None = None
    farm_id = ""
    messages = (doc.get("messages") if isinstance(doc, dict) else None) or []
    for message in messages:
        if not isinstance(message, dict):
            continue
        op_time = _num(message.get("op_time")) or op_time
        farm_id = str(message.get("farm_id") or farm_id)
        if message.get("msg_type") == MSG_ANIMAL_FEED:
            for yard in message.get("yards") or []:
                if not isinstance(yard, dict):
                    continue
                for animal in yard.get("animals") or []:
                    if not isinstance(animal, dict):
                        continue
                    animal_id = _num(animal.get("animal_id"))
                    if animal_id is None:
                        continue
                    fed.append({"animal_id": animal_id,
                                "yard_id": _num(yard.get("id")),
                                "last_feed_time": _num(animal.get("last_feed_time"))})
        if message.get("msg_type") == MSG_WAREHOUSE_CHANGE:
            for house in message.get("warehouses") or []:
                if not isinstance(house, dict):
                    continue
                for cost in house.get("items_cost") or []:
                    if not isinstance(cost, dict):
                        continue
                    item_id = _num(cost.get("item_id"))
                    count = _num(cost.get("count"))
                    if item_id is None or not count:
                        continue
                    costs.append({"item_id": item_id, "count": count,
                                  "category": _num(house.get("category")) or FEED_CATEGORY})
    return fed, costs, op_time, farm_id


def apply_feed_response(store, doc: object, *, plan: Plan | None = None,
                        sent_animals: tuple = (), source: str = "", note: str = "",
                        force: bool = False) -> ApplyReport:
    """把一份喂养响应**回写进数据库**（动物进生产 + 扣饲料 + 流水）。

    只在服务端确认成功（`result==1`）时调用。同源响应默认只应用一次
    （幂等键 = `animals-feed:<op_time>`），重复补账要显式 `force=True`。
    """
    report = ApplyReport()
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写数据库")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    fed, costs, op_time, farm_id = parse_feed_response(doc)
    if not fed:
        report.errors.append("响应里没有 msg_type 7（ANIMAL_FEED）的 animals —— 不知道喂了谁，拒绝回写")
        return report

    stamp = op_time or "unknown"
    key = source or f"{SOURCE_PREFIX}:{stamp}"
    done = [row for row in store.animal_log(limit=500)
            if str(row.get("source") or "").startswith(f"{key}:")]
    if done and not force:
        report.errors.append(f"这份响应已经补过账（animal_log 里有 {len(done)} 条同源记录，"
                             f"幂等键 {key}）；确认要再应用一次就加 --force")
        return report

    report.product_id = plan.product_id if plan else None
    report.op_time = op_time
    report.farm_id = farm_id

    sent_ids = {int(x) for x in sent_animals} or ({int(x) for x in plan.ids} if plan else set())
    if sent_ids and any(int(f["animal_id"]) not in sent_ids for f in fed):
        report.notes.append("响应里有我们没发出去的动物 —— 只回写**我们发过**的那些"
                            "（其余的等下次取数校正）")

    # 1) 逐只动物：写 last_feed_time / product_status=生产中 / left_time（与 panorama 同口径）
    for entry in fed:
        animal_id = int(entry["animal_id"])
        if sent_ids and animal_id not in sent_ids:
            continue
        rows = store.table_rows("farm_yard_animal", where={"animal_id": animal_id})
        if not rows:
            report.notes.append(f"当前快照里没有动物 {animal_id}，跳过（下次取数会自然校准）")
            continue
        row = rows[0]
        cfg = animal_config(row.get("animal_item_id")) or (plan.cfg if plan else {})
        last_feed = entry.get("last_feed_time")
        if last_feed is None:
            report.notes.append(f"动物 {animal_id}：响应没给 last_feed_time —— 跳过（不猜）")
            continue
        produce = int(cfg.get("time_produce_ms") or 0)
        left_time = (int(last_feed) + produce - int(op_time)) if (op_time and produce) else None
        try:
            mid = store.update_row(
                "farm_yard_animal", {"animal_id": animal_id},
                {"last_feed_time": int(last_feed),
                 "product_status": PRODUCT_STATUS_DEFAULT,
                 **({"left_time": left_time} if left_time is not None else {})},
                endpoint=ENDPOINT_PATH, status="applied",
                note=(f"喂养 {cfg.get('name') or ''}" + (f"（{note}）" if note else "")))
            report.mutations.append(mid)
        except SystemExit as exc:
            report.errors.append(f"动物 {animal_id} 回写失败：{exc}")
            continue
        report.animals.append({"animal_id": animal_id, "last_feed_time": int(last_feed),
                               "left_time": left_time, "yard_id": row.get("yard_id"),
                               "animal_item_id": row.get("animal_item_id")})
        cfg_feed = cfg.get("feed_id")
        log_id, _ = store.log_animal(
            kind="feed", yard_id=row.get("yard_id"), yard_item_id=row.get("yard_item_id"),
            animal_id=animal_id, animal_item_id=row.get("animal_item_id"),
            animal_name=cfg.get("name") or "", product_id=cfg.get("product_id"),
            product_name=cfg.get("product_name") or "", feed_id=cfg_feed,
            feed_name=cfg.get("feed_name") or "", feed_count=cfg.get("feed_count"),
            left_time=left_time, farm_id=farm_id, op_time=op_time, endpoint=ENDPOINT_PATH,
            source=f"{key}:{animal_id}",
            note=note or f"last_feed_time={last_feed}")
        if log_id:
            report.log_ids.append(log_id)

    if not report.animals:
        report.errors.append("没有一只动物能在当前快照里定位并回写 —— 未做任何改动")
        return report

    # 2) 扣饲料：以**响应实扣**为准（请求里根本没有饲料字段，这是唯一权威）
    report.feed_need = sum(int(a.get("feed_count") or 1) for a in report.animals) \
        if not plan else plan.feed_need
    for cost in costs:
        item_id, count = int(cost["item_id"]), int(cost["count"])
        category = int(cost.get("category") or FEED_CATEGORY)
        rows = store.table_rows("farm_warehouse_item",
                                where={"category": category, "item_id": item_id})
        if not rows:
            report.notes.append(f"仓库里没有 {category}/{item_id} {name_of(item_id)} 那一行，"
                                f"扣不掉 {count} 份（按响应记账，下次取数会自然校正）")
            continue
        before = int(rows[0].get("count") or 0)
        after = max(0, before - count)
        if before < count:
            report.notes.append(f"⚠ 响应扣了 {count} 份 {item_id} {name_of(item_id)}，"
                                f"但快照里只有 {before} 份（快照比操作早/晚？）—— 按 0 记")
        mid = store.update_row("farm_warehouse_item",
                               {"category": category, "item_id": item_id}, {"count": after},
                               endpoint=ENDPOINT_PATH, status="applied",
                               note=f"喂养扣料 -{count}（{name_of(item_id)}）")
        report.mutations.append(mid)
        report.costs.append({"item_id": item_id, "count": count, "owner": item_id,
                             "before": before, "after": after})
        report.stock_before, report.stock_after = before, after

    if costs and report.feed_need:
        actual = sum(int(c["count"]) for c in report.costs)
        if actual != report.feed_need:
            report.notes.append(f"⚠ 实扣 {actual} 份 与 配置表推算 {report.feed_need} 份 不一致"
                                "（以**响应**为准记账）")

    report.applied = True
    report.ok = not report.errors
    return report


def parse_harvest_response(doc: object) -> tuple[list[dict], list[dict], int | None, str, int | None]:
    """解出收获响应 → `(已收动物, 产物增量, op_time, farm_id, exp_inc)`。

    抓包 #21464 的响应结构（三种段）：

    * `msg_type 8`：`yards[].{id, animals:[{animal_id}]}` —— **只回 animal_id**，
      没有 last_feed_time / product_status；客户端自己把这两项改成「空闲」（见 `apply`）；
    * `msg_type 102`：`warehouses[].items_inc[{item_id,count}]` —— 注意是 **items_inc**，
      喂养那边是 `items_cost`，别弄反；
    * `msg_type 103`：`exp_inc` —— 收货给的经验。
    """
    harvested: list[dict] = []
    gains: list[dict] = []
    op_time: int | None = None
    farm_id = ""
    exp_inc: int | None = None
    messages = (doc.get("messages") if isinstance(doc, dict) else None) or []
    for message in messages:
        if not isinstance(message, dict):
            continue
        op_time = _num(message.get("op_time")) or op_time
        farm_id = str(message.get("farm_id") or farm_id)
        if message.get("msg_type") == MSG_ANIMAL_HARVEST:
            for yard in message.get("yards") or []:
                if not isinstance(yard, dict):
                    continue
                for animal in yard.get("animals") or []:
                    if not isinstance(animal, dict):
                        continue
                    animal_id = _num(animal.get("animal_id"))
                    if animal_id is None:
                        continue
                    harvested.append({"animal_id": animal_id,
                                      "yard_id": _num(yard.get("id"))})
        elif message.get("msg_type") == MSG_WAREHOUSE_CHANGE:
            for house in message.get("warehouses") or []:
                if not isinstance(house, dict):
                    continue
                for gain in house.get("items_inc") or []:
                    if not isinstance(gain, dict):
                        continue
                    item_id = _num(gain.get("item_id"))
                    count = _num(gain.get("count"))
                    if item_id is None or not count:
                        continue
                    gains.append({"item_id": item_id, "count": count,
                                  "category": _num(house.get("category")) or PRODUCT_CATEGORY})
        elif message.get("msg_type") == MSG_EXP_CHANGE:
            exp_inc = (_num(message.get("exp_inc")) or 0) + (exp_inc or 0)
    return harvested, gains, op_time, farm_id, exp_inc


def apply_harvest_response(store, doc: object, *, plan: HarvestPlan | None = None,
                           sent_animals: tuple = (), source: str = "", note: str = "",
                           force: bool = False) -> ApplyReport:
    """把一份收获响应**回写进数据库**（动物回空闲 + 产物入仓 + 流水）。

    只在服务端确认成功（`result==1`）时调用。幂等键 = `animals-harvest:<op_time>:<animal_id>`。

    回写口径照抄客户端 `replayAnimalHarvest`（bundle 7668-7690）：被收的动物
    `last_feed_time = TEMP_TIME(-1)`、`product_status = PRODUCE(0)` —— 即**回到空闲、
    等下次喂**；产物按 `msg 102 items_inc` 加进仓库，经验按 `msg 103 exp_inc` 记账。
    """
    report = ApplyReport(kind="harvest")
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写数据库")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    harvested, gains, op_time, farm_id, exp_inc = parse_harvest_response(doc)
    if not harvested:
        report.errors.append("响应里没有 msg_type 8（ANIMAL_HARVEST）的 animals —— "
                             "不知道收了谁，拒绝回写")
        return report

    stamp = op_time or "unknown"
    key = source or f"{SOURCE_PREFIX_HARVEST}:{stamp}"
    done = [row for row in store.animal_log(limit=500)
            if str(row.get("source") or "").startswith(f"{key}:")]
    if done and not force:
        report.errors.append(f"这份响应已经补过账（animal_log 里有 {len(done)} 条同源记录，"
                             f"幂等键 {key}）；确认要再应用一次就加 --force")
        return report

    report.product_id = plan.product_id if plan else None
    report.op_time = op_time
    report.farm_id = farm_id
    report.exp_inc = exp_inc

    sent_ids = {int(x) for x in sent_animals} or ({int(x) for x in plan.ids} if plan else set())
    if sent_ids and any(int(f["animal_id"]) not in sent_ids for f in harvested):
        report.notes.append("响应里有我们没发出去的动物 —— 只回写**我们发过**的那些"
                            "（其余的等下次取数校正）")

    # 1) 逐只动物：回到空闲（last_feed_time=-1 / product_status=0），记下收货时刻
    for entry in harvested:
        animal_id = int(entry["animal_id"])
        if sent_ids and animal_id not in sent_ids:
            continue
        rows = store.table_rows("farm_yard_animal", where={"animal_id": animal_id})
        if not rows:
            report.notes.append(f"当前快照里没有动物 {animal_id}，跳过（下次取数会自然校准）")
            continue
        row = rows[0]
        cfg = animal_config(row.get("animal_item_id")) or (plan.cfg if plan else {})
        patch = {"last_feed_time": TEMP_TIME, "product_status": PRODUCT_STATUS_DEFAULT}
        if op_time is not None:
            patch["last_collect_time"] = int(op_time)
        try:
            mid = store.update_row("farm_yard_animal", {"animal_id": animal_id}, patch,
                                   endpoint=ENDPOINT_HARVEST_PATH, status="applied",
                                   note=(f"收获产物 {cfg.get('product_name') or ''}"
                                         + (f"（{note}）" if note else "")))
            report.mutations.append(mid)
        except SystemExit as exc:
            report.errors.append(f"动物 {animal_id} 回写失败：{exc}")
            continue
        report.animals.append({"animal_id": animal_id, "yard_id": row.get("yard_id"),
                               "animal_item_id": row.get("animal_item_id"),
                               "product_id": cfg.get("product_id")})
        log_id, _ = store.log_animal(
            kind="harvest", yard_id=row.get("yard_id"), yard_item_id=row.get("yard_item_id"),
            animal_id=animal_id, animal_item_id=row.get("animal_item_id"),
            animal_name=cfg.get("name") or "", product_id=cfg.get("product_id"),
            product_name=cfg.get("product_name") or "",
            feed_id=None, feed_name="", feed_count=0, left_time=None,
            farm_id=farm_id, op_time=op_time, endpoint=ENDPOINT_HARVEST_PATH,
            source=f"{key}:{animal_id}",
            note=note or f"op_time={op_time}")
        if log_id:
            report.log_ids.append(log_id)

    if not report.animals:
        report.errors.append("没有一只动物能在当前快照里定位并回写 —— 未做任何改动")
        return report

    # 2) 产物入仓：以响应 `items_inc` 为准（这是唯一权威）
    for gain in gains:
        item_id, count = int(gain["item_id"]), int(gain["count"])
        category = int(gain.get("category") or PRODUCT_CATEGORY)
        rows = store.table_rows("farm_warehouse_item",
                                where={"category": category, "item_id": item_id})
        if not rows:
            # 仓库里本来没有这个产物（第一次收）→ 直接新增一行，别只记 note 把产物丢了
            try:
                mid = store.add_row("farm_warehouse_item",
                                    {"category": category, "item_id": item_id},
                                    {"count": count}, endpoint=ENDPOINT_HARVEST_PATH,
                                    status="applied",
                                    note=f"收获产物首次入库 +{count}（{name_of(item_id)}）")
            except (KeyError, SystemExit) as exc:
                report.notes.append(f"仓库里没有 {category}/{item_id} {name_of(item_id)} 那一行，"
                                    f"也加不进去（{exc}）—— 按响应记在流水里，下次取数会自然校正")
                continue
            report.mutations.append(mid)
            report.gains.append({"item_id": item_id, "count": count, "before": 0, "after": count})
            report.stock_before, report.stock_after = 0, count
            continue
        before = int(rows[0].get("count") or 0)
        after = before + count
        mid = store.update_row("farm_warehouse_item",
                               {"category": category, "item_id": item_id}, {"count": after},
                               endpoint=ENDPOINT_HARVEST_PATH, status="applied",
                               note=f"收获产物 +{count}（{name_of(item_id)}）")
        report.mutations.append(mid)
        report.gains.append({"item_id": item_id, "count": count,
                             "before": before, "after": after})
        report.stock_before, report.stock_after = before, after

    total_gain = sum(int(g["count"]) for g in report.gains)
    if gains and total_gain != len(report.animals):
        report.notes.append(f"产物 {total_gain} 份 与 收货动物 {len(report.animals)} 只 不一致"
                            "（品种不同/加成溢出？以响应为准记账）")

    report.applied = True
    report.ok = not report.errors
    return report


# ============================================================================
# 五、数据来源：读库（毫秒级、不发包）或先刷新一份快照
# ============================================================================

def open_store(db_path: Path, *, no_db: bool = False):
    if no_db:
        return None
    sys.path.insert(0, str(HERE))
    import lover_db

    return lover_db.Store(db_path)


def current_animals(store, *, refresh: bool = False, token: str | None = None,
                    fv: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                    use_proxy: bool = False,
                    force_refresh: bool = False) -> tuple[list[dict], list[dict], int, str]:
    """取「当前栏 + 动物行」→ `(栏行, 动物行, 报文时刻ms, 来源说明)`。

    默认**读库**（当前快照，毫秒级、不发包）；`refresh=True` 时先发一次 panorama 取最新数据
    并入库（只读接口，单独一次请求，失败即中止）。
    """
    if refresh:
        import lover_fetch

        # 采集也要过节流：--refresh 是人工意图，但同样受最小间隔/配额约束
        # （被拒时 fetch 会返回 ok=False 并给出「还要等多久」，脚本据此中止，不发业务请求）
        result = lover_fetch.fetch(token=token, fv=fv, timeout=timeout,
                                   use_proxy=use_proxy, pace_reason="script",
                                   force=bool(force_refresh))
        if not result.ok:
            raise SystemExit(f"✗ 刷新最新数据失败（{result.error}）—— 已中止，没发喂养请求")
        doc = result.doc
        if isinstance(doc, dict) and doc.get("result") not in (None, 1):
            raise SystemExit(f"✗ 刷新拿到的 result={doc.get('result')}（多半是 token 过期），"
                             "已中止，没发喂养请求")
        if store is not None:
            meta = {"size": result.size, "status": f"HTTP {result.status}", "date": "",
                    "request": (result.request_text or "").split("\n", 1)[0].strip()}
            store.save_snapshot(doc, meta, source=str(result.response_path or ""), kind="fetch")
            yards, animals = animal_rows(store)
            snap = store.current_snapshot() or {}
            base_ms = int(snap.get("taken_ms") or result.ts or 0)
            return yards, animals, base_ms, f"刚取回的最新快照 #{snap.get('id')}（{result.summary()}）"
        raise SystemExit("✗ --no-db 时无法把刷新结果入库（喂养要能对账，必须入库）")

    if store is None:
        raise SystemExit("✗ --no-db 又没有 --refresh：没有数据可挑。"
                         "要么给出 --db，要么加 --refresh 先取一份最新数据。")
    snap = store.current_snapshot()
    if not snap:
        raise SystemExit("✗ 数据库里还没有快照：先跑 python lover_fetch.py --send，"
                         "或加 --refresh 取一份。")
    yards, animals = animal_rows(store)
    base_ms = int(snap.get("taken_ms") or 0)
    return yards, animals, base_ms, (f"数据库当前快照 #{snap['id']}（{snap.get('taken_at')}）")


def print_overview(yards: list[dict], animals: list[dict], origin: str, base_ms: int, store) -> None:
    """只读概览：每栏几只、各自什么状态、饲料够不够。"""
    stamp = (f" ｜ 报文时刻 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(base_ms / 1000))}"
             if base_ms else "")
    print(f"数据来源：{origin}{stamp}")
    if not yards:
        print("（当前快照里没有动物栏 —— 可能还没建栏，或数据没取回来）")
        return
    now = int(time.time() * 1000)
    by_yard: dict[int, list[dict]] = {}
    for animal in animals:
        by_yard.setdefault(int(animal.get("yard_id") or 0), []).append(animal)
    print(f"共 {len(yards)} 座栏 / {len(animals)} 只动物")
    feeds: dict[int, int] = {}
    for yard in yards:
        yard_id = int(yard.get("id") or 0)
        ycfg = yard_config(yard.get("item_id"))
        rows = by_yard.get(yard_id, [])
        states: dict[str, int] = {}
        for animal in rows:
            state = animal_state(animal, now_ms=now)
            states[state] = states.get(state, 0) + 1
            cfg = animal_config(animal.get("animal_item_id"))
            if cfg.get("feed_id"):
                feeds[cfg["feed_id"]] = feeds.get(cfg["feed_id"], 0) + 1
        summary = "／".join(f"{STATE_LABELS.get(k, k)} {v}" for k, v in sorted(states.items())) or "空"
        cap = ycfg.get("capacity")
        print(f"  栏 {yard_id} {ycfg.get('name') or yard.get('item_id')}"
              f"（{ycfg.get('animal_name') or ''}，{len(rows)}/{cap or '?'}）"
              f" ｜ {summary}")
        for animal in sorted(rows, key=lambda r: int(r.get("animal_id") or 0)):
            state = animal_state(animal, now_ms=now)
            cfg = animal_config(animal.get("animal_item_id"))
            left = animal.get("left_time")
            tail = (f"left_time={left} ≈ {human_ms(left)}"
                    if state in (ST_PRODUCING, ST_STALE) and left is not None else "")
            print(f"      · {animal.get('animal_id')} {cfg.get('name') or ''}"
                  f" → 产物 {cfg.get('product_id')} {cfg.get('product_name') or ''}"
                  f" ｜ {STATE_LABELS.get(state, state)}"
                  f" ｜ last_feed_time={animal.get('last_feed_time')}"
                  + (f" ｜ {tail}" if tail else ""))
    if feeds:
        print("饲料库存：")
        for feed_id, need in sorted(feeds.items()):
            stock = feed_stock(store, feed_id)
            print(f"  · {feed_id} {name_of(feed_id)}：库存 {stock if stock is not None else '?'} 份"
                  f"（{need} 只相关动物，每只 1 份/次）")


def cmd_apply_response(store, args) -> int:
    """离线补账：把落盘的响应按同一套回写逻辑补进库（幂等键去重）。

    喂养（msg 7）与收获（msg 8）都走这里 —— 按响应里的段类型自动分辨，
    文件名不必遵守 `animals-harvest-*` 也能补。
    """
    import lover_db

    path = Path(args.apply_response)
    if not path.is_file():
        print(f"✗ 找不到响应文件：{path}")
        return 1
    doc, meta = lover_db.read_report(path)
    if store is None:
        print("✗ 补账需要数据库（不要加 --no-db）")
        return 1
    kinds = {message.get("msg_type") for message in
             ((doc or {}).get("messages") or []) if isinstance(message, dict)}
    if MSG_ANIMAL_HARVEST in kinds:
        report = apply_harvest_response(store, doc, note=f"{path.name}",
                                        force=bool(args.force))
    else:
        report = apply_feed_response(store, doc, plan=None, sent_animals=(),
                                     note=f"{path.name}", force=bool(args.force))
    for line in report.lines():
        print(line)
    print(report.summary())
    return 0 if report.ok else 1


def cmd_harvest(store, args, yards: list[dict], animals: list[dict], base_ms: int) -> int:
    """`--harvest`：收动物产物（dry-run / --send），流程与喂养逐条对称。"""
    picked, notes = pick_harvestable(animals, yard_ids=tuple(args.yard_id),
                                     animal_ids=tuple(args.animal_id),
                                     max_animals=args.max_animals)
    for note in notes:
        print("  · " + note)
    if not picked:
        print("\n没有可收的动物（都没到产出时间 / 已收过），退出（只读，什么都没改）。")
        return 0

    feed_plans, group_notes = group_by_product(picked, max_batches=args.max_batches)
    for note in group_notes:
        print("  · " + note)
    plans = [HarvestPlan(product_id=p.product_id, animals_rows=p.animals_rows)
             for p in feed_plans]
    if not plans:
        print("\n没有可发的请求，退出。")
        return 0

    print("")
    for plan in plans:
        print("计划：" + plan.describe())

    problems: list[str] = []
    for plan in plans:
        problems += [f"[{plan.product_id}] {p}" for p in
                     harvest_precheck(plan, animals=animals, yards=yards, store=store,
                                      base_ms=base_ms)]
    if problems:
        print("\n✗ 前置校验未通过（**没有发出任何请求**）：")
        for problem in problems:
            print("  - " + problem)
        return 2

    print(f"\n准备发 {len(plans)} 条收获请求（每条新 ts / 新签名；不重试）："
          f"{len(picked)} 只动物，{'真发' if args.send else 'dry-run'}")

    for index, plan in enumerate(plans, 1):
        batch = plan_harvest_batch(plan, token=args.token, fv=args.fv)
        verify_batch(batch, token=args.token, fv=args.fv)
        print(f"\n── 第 {index}/{len(plans)} 条  {plan.cfg.get('name') or plan.species_id}"
              f"  {plan.count} 只 → 收产物 {plan.product_id}  ts={batch.ts}")
        print(f"   明文 d = {batch.signing_payload}")
        if args.raw:
            print(boxed("原始请求", batch.request_text))
        else:
            print(f"   body   = {batch.body}")
        if not args.send:
            continue
        try:
            request_text, response_text, status, payload, req_path, resp_path = send_batch(
                batch, timeout=args.timeout, use_proxy=args.use_proxy)
        except Exception as error:  # noqa: BLE001
            print(f"\n✗ 第 {index} 条请求失败（已停止，不重试）：{type(error).__name__}: {error}")
            return 1
        if args.raw:
            print(boxed("原始响应", response_text))
        if args.json:
            print(payload)
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            print(f"✗ 响应不是 JSON（HTTP {status}），已停止，未回写")
            return 1
        if status != 200 or (response_doc or {}).get("result") != 1:
            print(f"✗ 未被受理（HTTP {status} result={(response_doc or {}).get('result')}）—— "
                  f"已停止，未回写；报文 {resp_path.name}")
            return 1
        report = apply_harvest_response(store, response_doc, plan=plan,
                                        sent_animals=tuple(plan.ids),
                                        source=f"{SOURCE_PREFIX_HARVEST}:{batch.ts}",
                                        note=plan.describe())
        for line in report.lines():
            print(line)
        print(report.summary())
        if not report.ok:
            return 1
        if index < len(plans) and args.delay:
            time.sleep(args.delay)
    return 0


# ============================================================================
# 六、自检
# ============================================================================

def selftest() -> int:
    """离线自检：构造「两座栏 + 可喂/生产中/待收/已过期四种动物」，验证
    状态判定 / 分桶 / 本地校验 / 签名 / 解码 / 回写。

    **不发包**：`plan_batch()` 只算签名与原文；回写走的是真脚本里的同一个
    `apply_feed_response()`，所以覆盖的是真路径。
    """
    import tempfile

    sys.path.insert(0, str(HERE))
    import lover_db

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    # --- 配置链（真实配置表：鸡舍 103001 → 母鸡 104001 → 鸡蛋 202001 → 鸡饲料 203001）---
    hen = animal_config(104001)
    cow = animal_config(104002)
    check("104001 母鸡：产物=202001、饲料=203001、产出 1200s",
          hen.get("product_id") == 202001 and hen.get("feed_id") == 203001
          and hen.get("time_produce_ms") == 1200000,
          str(hen))
    check("104002 奶牛：产物=202002、饲料=203002",
          cow.get("product_id") == 202002 and cow.get("feed_id") == 203002, str(cow))
    coop = yard_config(103001)
    check("103001 鸡舍：能养 104001、容量 6",
          coop.get("animal_item_id") == 104001 and coop.get("capacity") == 6, str(coop))
    check("配置链三跳一致（栏→物种→产物→饲料）",
          yard_config(103001)["animal_item_id"] == 104001
          and animal_config(yard_config(103001)["animal_item_id"])["product_id"] == 202001
          and animal_config(104001)["feed_id"] == 203001)
    check("非动物 ID 查不出动物配置（不瞎猜）",
          animal_config(202001) == {} and animal_config(103001) == {})

    # --- 状态判定 ---
    now = 1792158000000
    idle = {"animal_id": 1, "animal_item_id": 104001, "product_status": 0, "last_feed_time": -1}
    producing = {"animal_id": 2, "animal_item_id": 104001, "product_status": 0,
                 "last_feed_time": now - 60000}
    ready = {"animal_id": 3, "animal_item_id": 104001, "product_status": 1,
             "last_feed_time": now - 1000}
    stale = {"animal_id": 4, "animal_item_id": 104001, "product_status": 0,
             "last_feed_time": now - 3000000}
    check("从未喂过（last_feed_time=-1）→ idle 可喂",
          animal_state(idle, now_ms=now) == ST_IDLE)
    check("喂了 1 分钟（产出 20 分钟）→ producing 不喂",
          animal_state(producing, now_ms=now) == ST_PRODUCING)
    check("product_status=1 → ready（该去收，不是喂）",
          animal_state(ready, now_ms=now) == ST_READY)
    check("过了产出时间但还没标记 → stale（也别喂）",
          animal_state(stale, now_ms=now) == ST_STALE)
    check("未知物种 → unknown（不喂）",
          animal_state({"animal_item_id": 999999}, now_ms=now) == ST_UNKNOWN)
    check("last_feed_time=0 不算「空闲」（客户端只把 TEMP_TIME=-1 当从未喂过，0 会被算成已过期）",
          animal_state({"animal_item_id": 104001, "product_status": 0,
                        "last_feed_time": 0}, now_ms=now) == ST_STALE)

    # --- 统一「剩余时间」口径：空闲动物的 left_time 是服务端垃圾值，绝不能当倒计时 ---
    junk_idle = {"animal_id": 5, "animal_item_id": 104002, "product_status": 0,
                 "last_feed_time": -1, "left_time": -2242071481}
    junk_idle2 = {"animal_id": 6, "animal_item_id": 104002, "product_status": 0,
                  "last_feed_time": -1, "left_time": 2011956}
    check("空闲动物 left_time=-2242071481 → 没有倒计时（None），不是「已过 25 天」",
          animal_left_ms(junk_idle, now_ms=now) is None)
    check("空闲动物 left_time=+2011956 也不能当「还剩 33 分」",
          animal_left_ms(junk_idle2, now_ms=now) is None)
    check("空闲动物的状态文案是「空闲」（三处共用这一句）",
          animal_status_text(junk_idle, now_ms=now) == "空闲",
          animal_status_text(junk_idle, now_ms=now))
    check("生产中：剩余 = 产出时长 − 已喂时长",
          animal_left_ms(producing, now_ms=now) == 1140000,
          str(animal_left_ms(producing, now_ms=now)))
    check("可收取 → 剩余 0（不是负数）", animal_left_ms(ready, now_ms=now) == 0)
    check("已到期（服务端没标 FINISH）→ 剩余 0 且文案写「已到期」",
          animal_left_ms(stale, now_ms=now) == 0
          and "已到期" in animal_status_text(stale, now_ms=now))
    check("配置缺失 → 既判不出状态也拿不到倒计时（不瞎猜）",
          animal_left_ms({"animal_item_id": 999999}, now_ms=now) is None
          and animal_due_ms({"animal_item_id": 999999}) is None)

    tmp = Path(tempfile.mkdtemp(prefix="lover_feed_selftest_"))
    try:
        # --- 构造一份快照：鸡舍 6 只（4 可喂 + 1 生产中 + 1 待收）+ 牛舍 2 只（1 可喂 + 1 过期）---
        coop_id, cow_id = 9362689001, 9362689002
        animals_coop = [
            {"animal_id": 11, "animal_item_id": 104001, "product_status": 0, "last_feed_time": -1},
            {"animal_id": 12, "animal_item_id": 104001, "product_status": 0, "last_feed_time": -1},
            {"animal_id": 13, "animal_item_id": 104001, "product_status": 0, "last_feed_time": -1},
            {"animal_id": 14, "animal_item_id": 104001, "product_status": 0, "last_feed_time": -1},
            {"animal_id": 15, "animal_item_id": 104001, "product_status": 0,
             "last_feed_time": 1792157000000},
            {"animal_id": 16, "animal_item_id": 104001, "product_status": 1,
             "last_feed_time": 1792157000000},
        ]
        animals_cow = [
            {"animal_id": 21, "animal_item_id": 104002, "product_status": 0, "last_feed_time": -1},
            {"animal_id": 22, "animal_item_id": 104002, "product_status": 0,
             "last_feed_time": 1792100000000},
        ]
        doc = {"result": 1, "messages": [
            {"op_time": now, "msg_type": 2, "yards": [
                {"id": coop_id, "item_id": 103001, "x": 13, "y": 21, "animals": animals_coop},
                {"id": cow_id, "item_id": 103002, "x": 21, "y": 23, "animals": animals_cow},
            ]},
            {"op_time": now, "msg_type": 3, "warehouses": [
                {"category": 2, "items": [
                    {"item_id": 203001, "count": 2},      # 鸡饲料只有 2 份（4 只可喂 → 不够）
                    {"item_id": 203002, "count": 9},
                ]},
            ]},
        ]}
        store = lover_db.Store(tmp / "feed.sqlite3")
        store.save_snapshot(doc, {"note": "selftest"}, source="selftest", kind="selftest")
        snap = store.current_snapshot()
        base_ms = int(snap.get("taken_ms") or now)
        yards, animals = animal_rows(store)
        check("自检快照：2 座栏 / 8 只动物", len(yards) == 2 and len(animals) == 8,
              f"{len(yards)}/{len(animals)}")

        # --- 分组：兽栏卡片 / 动物明细 / 逐栏操作共用的那一份 ---
        groups = yard_groups(yards, animals, now_ms=now, base_ms=base_ms)
        check("分组条目数 = 栏数", len(groups) == len(yards), str(len(groups)))
        check("分组里动物总数 = 表里的动物数（一处也不能多/少）",
              sum(g["total"] for g in groups) == len(animals),
              f"{sum(g['total'] for g in groups)} vs {len(animals)}")
        coop_group = next(g for g in groups if g["yard_id"] == coop_id)
        check("鸡舍：可喂 4 / 生产中 1 / 可收 1（与 pick_animals 同一口径）",
              (len(coop_group["idle"]), len(coop_group["producing"]),
               len(coop_group["ready"])) == (4, 1, 1),
              f"{len(coop_group['idle'])}/{len(coop_group['producing'])}/{len(coop_group['ready'])}")
        cow_group = next(g for g in groups if g["yard_id"] == cow_id)
        check("牛舍：可喂 1，另一只已过产出时间算「可收」（不是「可喂」）",
              (len(cow_group["idle"]), len(cow_group["ready"])) == (1, 1),
              f"{len(cow_group['idle'])}/{len(cow_group['ready'])}")
        check("每只动物都被预置了状态与剩余（渲染层不再各算一遍）",
              all("state" in a and "left_ms" in a and "status" in a
                  for g in groups for a in g["animals"]))
        check("空栏也会出现在分组里（不会因为没动物就漏掉一栏）",
              len(yard_groups([{"id": 1, "item_id": 103001}], [], now_ms=now)) == 1)
        # 与逐栏操作的数字对齐：分组算出的「可喂/可收」= pick_* 挑出来的数
        feed_pick, _ = pick_animals(animals, all_idle=True, now_ms=now)
        harvest_pick, _ = pick_harvestable(animals, all_ready=True, now_ms=now)
        check("分组「可喂」总数 = pick_animals 的结果数",
              sum(len(g["idle"]) for g in groups) == len(feed_pick),
              f"{sum(len(g['idle']) for g in groups)} vs {len(feed_pick)}")
        check("分组「可收」总数 = pick_harvestable 的结果数",
              sum(len(g["ready"]) for g in groups) == len(harvest_pick),
              f"{sum(len(g['ready']) for g in groups)} vs {len(harvest_pick)}")

        # --- 选动物：只挑 idle ---
        picked, notes = pick_animals(animals, all_idle=True, now_ms=now)
        picked_ids = sorted(int(a["animal_id"]) for a in picked)
        check("只挑 idle 的动物（11/12/13/14/21）", picked_ids == [11, 12, 13, 14, 21], str(picked_ids))
        check("不给 --all/--yard-id 时一只都不挑",
              pick_animals(animals, now_ms=now)[0] == [])
        check("按栏过滤（只挑牛舍 → 21）",
              [int(a["animal_id"]) for a in pick_animals(animals, yard_ids=(str(cow_id),),
                                                         all_idle=True)[0]] == [21])
        check("按动物过滤（指定 12 → 只有 12）",
              [int(a["animal_id"]) for a in pick_animals(animals, animal_ids=("12",),
                                                         all_idle=True)[0]] == [12])
        check("说明里写清了跳过几只因什么状态",
              any("跳过" in note for note in notes), str(notes))

        # --- 分桶：两个物种 → 两条请求 ---
        plans, bucket_notes = group_by_product(picked)
        check("按产物分桶：鸡蛋 202001 + 牛奶 202002 两条请求",
              [p.product_id for p in plans] == [202001, 202002],
              str([p.product_id for p in plans]))
        check("鸡蛋那条 4 只、牛奶那条 1 只",
              [p.count for p in plans] == [4, 1], str([p.count for p in plans]))
        check("每桶只含一个物种（绝无混品种）",
              all(len({int(a["animal_item_id"]) for a in p.animals_rows}) == 1 for p in plans))
        # 回归：动物一多、桶数超过批次上限时，说明里要算「前 N 桶里有多少只」。
        # 这里曾经写成 `plans[:_]` → NameError，整条养殖预演在真库直接失败。
        limited, limit_notes = group_by_product(picked, max_batches=1)
        check("超过批次上限：只发前 N 条且说明写清楚了",
              len(limited) == 1 and any("超过单次上限 1" in n for n in limit_notes),
              str(limit_notes))

        hen_plan = plans[0]
        check("计划说明写明每只吃多少饲料、共多少份",
              "共 4 份" in hen_plan.describe() and "203001" in hen_plan.describe(),
              hen_plan.describe())

        # --- 本地校验 1：饲料不够（鸡饲料 2 份 < 4 只）---
        problems = precheck(hen_plan, animals=animals, yards=yards, store=store, base_ms=base_ms)
        check("饲料不够 → 明确报出差多少并拒绝发送",
              any("饲料不够" in p and "差 2 份" in p for p in problems), str(problems))
        cow_plan = plans[1]
        check("牛奶那条（牛饲料 9 份 ≥ 1）本地校验通过",
              not precheck(cow_plan, animals=animals, yards=yards, store=store, base_ms=base_ms),
              str(precheck(cow_plan, animals=animals, yards=yards, store=store, base_ms=base_ms)))

        # --- 本地校验 2：串栏（把牛舍的牛塞进鸡舍那条请求）---
        cow_row = next(a for a in animals if int(a["animal_id"]) == 21)
        wrong = Plan(product_id=202002, animals_rows=[{**cow_row, "animal_item_id": 104001}])
        wrong_problems = precheck(wrong, animals=animals, yards=yards, store=store, base_ms=base_ms)
        check("串栏（牛舍的牛放进鸡舍请求）→ 报「串栏」并不发",
              any("串栏" in p for p in wrong_problems), str(wrong_problems))

        # --- 本地校验 3：产物与物种不匹配 ---
        mismatched = Plan(product_id=202002, animals_rows=[{**animals_coop[0]}])
        mis_problems = precheck(mismatched, animals=animals, yards=yards, store=store,
                                base_ms=base_ms)
        check("产物↔物种不匹配 → 报「会扣错饲料」并不发",
              any("扣错饲料" in p for p in mis_problems), str(mis_problems))

        # --- 本地校验 4：未知物种 / 缺 material ---
        unknown = Plan(product_id=202001, animals_rows=[{"animal_id": 99, "animal_item_id": 999999,
                                                         "yard_id": coop_id}])
        check("未知物种 → 拒绝",
              any("没有动物配置" in p for p in precheck(unknown, animals=animals, yards=yards,
                                                        store=store)))

        # --- 请求拼装 + 自洽校验 ---
        batch = plan_batch(cow_plan, token="selftest-token", fv="3091")
        check("请求体形如抓包：item_id + yards_info（紧凑、无空格）",
              batch.body.startswith("item_id=202002&yards_info=[{")
              and '"yard_id":"%d"' % cow_id in batch.body
              and '"last_interval":0' in batch.body and ", " not in batch.body,
              batch.body[:160])
        check("yard_id 是字符串（设备端拿对象键当 id）",
              f'"yard_id":"{cow_id}"' in batch.body, batch.body[:120])
        verify_batch(batch, token="selftest-token", fv="3091")
        check("签名自洽校验通过（verify_batch 不抛）", True)

        # --- 用 #22374 的真实报文回放签名 ---
        import lover_sig

        real_yards = ('[{"yard_id":"9362689331","animals":[{"id":185673946,"last_interval":0},'
                      '{"id":185673947,"last_interval":0},{"id":186424884,"last_interval":0},'
                      '{"id":186424885,"last_interval":0},{"id":185673945,"last_interval":0},'
                      '{"id":186424886,"last_interval":0}]}]')
        sample = {"item_id": 202001, "yards_info": real_yards,
                  "access_token": "<ACCESS_TOKEN>", "fv": 3091,
                  "ts": 1792157779196}
        replay = lover_sig.calculate_sig("POST", ENDPOINT_PATH, sample)
        check("抓包样本（#22374，6 只鸡一条请求）的 sig 能被复算出来（0aff05ab…）",
              replay == "0aff05ab0fa21f0769465df9a74b153a", replay)
        check("批量样本的签名明文与设备端一致（yards_info 原样进明文）",
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, sample)
              .endswith(f";{real_yards}=yards_info;"),
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, sample)[-80:])
        check("我们自己拼的 yards_info 与设备端同构（键序 yard_id→animals→id→last_interval）",
              yards_info_payload([{"yard_id": 9362689331, "animal_id": 7}])
              == '[{"yard_id":"9362689331","animals":[{"id":7,"last_interval":0}]}]',
              yards_info_payload([{"yard_id": 9362689331, "animal_id": 7}]))

        # --- 响应解码（#22374 的响应原文）---
        real_resp = {"result": 1, "messages": [
            {"op_time": 1792157781087, "yards": [{"animals": [
                {"animal_id": 185673946, "last_feed_time": 1792157781032},
                {"animal_id": 185673947, "last_feed_time": 1792157781032}], "id": 9362689331}],
             "msg_type": 7, "adAccelerate": 0},
            {"warehouses": [{"items_cost": [{"item_id": 203001, "count": 2}], "category": 2}],
             "op_time": 1792157781087, "msg_type": 102, "farm_id": "985100000000001"},
        ]}
        fed, costs, op_time, farm_id = parse_feed_response(real_resp)
        check("解出 msg 7 的 2 只动物 + msg 102 的实扣饲料",
              len(fed) == 2 and costs == [{"item_id": 203001, "count": 2, "category": 2}]
              and op_time == 1792157781087 and farm_id == "985100000000001",
              f"{fed}/{costs}")

        # --- 回写：把牛舍那只喂掉（假响应，结构同 #22374）---
        resp = {"result": 1, "messages": [
            {"op_time": now + 1, "yards": [{"animals": [{"animal_id": 21,
                                                         "last_feed_time": now + 1}],
                                            "id": cow_id}], "msg_type": 7, "adAccelerate": 0},
            {"warehouses": [{"items_cost": [{"item_id": 203002, "count": 1}], "category": 2}],
             "op_time": now + 1, "msg_type": 102, "farm_id": "SELFTEST"},
        ]}
        report = apply_feed_response(store, resp, plan=cow_plan, sent_animals=(21,))
        check("喂养回写成功", report.ok and report.applied, report.summary())
        row = store.table_rows("farm_yard_animal", where={"animal_id": 21})[0]
        check("动物 last_feed_time 按响应写回",
              int(row["last_feed_time"]) == now + 1, str(row))
        check("left_time 按「last_feed_time + 产出 − op_time」写回（牛 3600s → 3600000）",
              int(row["left_time"]) == 3600000, str(row["left_time"]))
        check("product_status 置 0（开始生产）", int(row["product_status"]) == 0, str(row))
        check("饲料按响应实扣",
              int(store.table_rows("farm_warehouse_item",
                                   where={"category": 2, "item_id": 203002})[0]["count"]) == 8,
              str(store.table_rows("farm_warehouse_item", where={"item_id": 203002})))
        check("animal_log 记了一条流水（feed 幂等键）",
              len(store.animal_log(limit=10)) == 1
              and store.animal_log(limit=10)[0]["source"].startswith("animals-feed:"),
              str(store.animal_log(limit=10)))
        check("流水里记了「喂了谁 / 吃什么饲料」",
              store.animal_log(limit=10)[0]["feed_id"] == 203002
              and store.animal_log(limit=10)[0]["product_id"] == 202002,
              str(store.animal_log(limit=10)[0]))
        check("回写后没有残留 mutation", not store.pending_mutations())

        again = apply_feed_response(store, resp, plan=cow_plan, sent_animals=(21,))
        check("同一份响应再应用一次 → 被幂等键挡下（不重复扣料）",
              not again.ok and any("已经补过账" in e for e in again.errors), str(again.errors))
        check("幂等：饲料没有再扣一遍",
              int(store.table_rows("farm_warehouse_item",
                                   where={"category": 2, "item_id": 203002})[0]["count"]) == 8)

        # --- 已喂过的动物不会再被挑中 ---
        _, animals_after = animal_rows(store)
        picked_after, _ = pick_animals(animals_after, yard_ids=(str(cow_id),), all_idle=True,
                                       now_ms=now + 1000)
        check("刚喂过的动物（生产中）不会再被挑中",
              [int(a["animal_id"]) for a in picked_after] == [], str(picked_after))

        # --- 移走一条仓库行后仍能回写（只记 note，不炸）---
        store.drop_row("farm_warehouse_item", {"category": 2, "item_id": 203001})
        resp2 = {"result": 1, "messages": [
            {"op_time": now + 2, "yards": [{"animals": [{"animal_id": 22,
                                                         "last_feed_time": now + 2}],
                                            "id": cow_id}], "msg_type": 7},
            {"warehouses": [{"items_cost": [{"item_id": 203001, "count": 2}], "category": 2}],
             "op_time": now + 2, "msg_type": 102},
        ]}
        report2 = apply_feed_response(store, resp2, sent_animals=(22,))
        check("仓库里没有那行饲料时不炸，只记 note",
              report2.ok and any("扣不掉" in n for n in report2.notes),
              f"{report2.summary()} ｜ {report2.notes}")

        # ---- 收获（animals/harvest；抓包 #21464 实证）----
        _, animals_h = animal_rows(store)
        ready_rows, ready_notes = pick_harvestable(animals_h, now_ms=now + 3000)
        check("收获只挑「有产物待收」的（ready 的 16 号）",
              [int(a["animal_id"]) for a in ready_rows] == [16],
              f"{[int(a['animal_id']) for a in ready_rows]} ｜ {ready_notes}")

        hp = HarvestPlan(product_id=202001, animals_rows=ready_rows)
        idle_row = next(a for a in animals_h if int(a["animal_id"]) == 11)
        idle_plan = HarvestPlan(product_id=202001, animals_rows=[idle_row])
        idle_problems = harvest_precheck(idle_plan, animals=animals_h, yards=yards, store=store)
        check("没产物可收的动物被本地拦住（不发「收了个空气」的请求）",
              any("没有产物可收" in p for p in idle_problems), str(idle_problems))
        check("可收的动物本地校验通过",
              not harvest_precheck(hp, animals=animals_h, yards=yards, store=store))

        hbatch = plan_harvest_batch(hp, token="selftest-token", fv="3091")
        check("收获请求形如 #21464：item_id + yards_info（animals 是**裸 ID 数组**）",
              hbatch.body.startswith("item_id=202001&yards_info=[{")
              and f'"yard_id":"{coop_id}"' in hbatch.body
              and '"animals":[16]' in hbatch.body
              and "last_interval" not in hbatch.body,
              hbatch.body[:160])
        check("收获 batch 走 harvest 端点、落盘名 animals-harvest-*",
              hbatch.endpoint == ENDPOINT_HARVEST
              and hbatch.stem.startswith(SOURCE_PREFIX_HARVEST), hbatch.stem)
        verify_batch(hbatch)
        check("收获签名按 animals/harvest 路径自洽（verify_batch 不抛）", True)

        # 抓包 #21464 的真实报文回放：sig 能复算 = 端点路径与参数形态都对
        real_h_yards = '[{"yard_id":"9362689331","animals":[185673946,186424885,186424886]}]'
        h_sample = {"item_id": 202001, "yards_info": real_h_yards,
                    "access_token": "<ACCESS_TOKEN>", "fv": 3091,
                    "ts": 1792156457739}
        h_sig = lover_sig.calculate_sig("POST", ENDPOINT_HARVEST_PATH, h_sample)
        check("抓包 #21464 的 sig 能复算出来（0a33e018…）",
              h_sig == "0a33e018fd04b1c9fac27c05207f888f", h_sig)

        real_h_resp = {"result": 1, "messages": [
            {"op_time": 1792156459887, "yards": [{"animals": [
                {"animal_id": 185673946}, {"animal_id": 186424885},
                {"animal_id": 186424886}], "id": 9362689331}], "msg_type": 8, "adAccelerate": 0},
            {"warehouses": [{"category": 2, "items_inc": [{"item_id": 202001, "count": 3}]}],
             "op_time": 1792156459887, "msg_type": 102, "farm_id": "985100000000001"},
            {"op_time": 1792156459887, "exp_inc": 6, "msg_type": 103,
             "farm_id": "985100000000001"},
        ]}
        h_animals, h_gains, h_op, h_farm, h_exp = parse_harvest_response(real_h_resp)
        check("解出 #21464 响应：3 只动物 + items_inc 3 份 + exp 6",
              len(h_animals) == 3
              and h_gains == [{"item_id": 202001, "count": 3, "category": 2}]
              and h_exp == 6 and h_op == 1792156459887 and h_farm == "985100000000001",
              f"{h_animals}/{h_gains}/{h_exp}")

        h_resp = {"result": 1, "messages": [
            {"op_time": now + 10, "yards": [{"animals": [{"animal_id": 16}], "id": coop_id}],
             "msg_type": 8},
            {"warehouses": [{"category": 2, "items_inc": [{"item_id": 202001, "count": 1}]}],
             "op_time": now + 10, "msg_type": 102, "farm_id": "SELFTEST"},
            {"op_time": now + 10, "exp_inc": 2, "msg_type": 103, "farm_id": "SELFTEST"},
        ]}
        hrep = apply_harvest_response(store, h_resp, plan=hp, sent_animals=(16,))
        row16 = store.table_rows("farm_yard_animal", where={"animal_id": 16})[0]
        check("收获回写：动物回到空闲（last_feed_time=-1 / product_status=0 / 记收货时刻）",
              hrep.ok and int(row16["last_feed_time"]) == -1
              and int(row16["product_status"]) == 0
              and int(row16.get("last_collect_time") or 0) == now + 10, str(row16))
        egg_row = store.table_rows("farm_warehouse_item",
                                   where={"category": 2, "item_id": 202001})
        check("收获回写：产物入仓（仓库里本来没这行 → 自动新增）",
              bool(egg_row) and int(egg_row[0]["count"]) == 1, str(egg_row))
        check("收获流水 kind=harvest、幂等键 animals-harvest:*",
              any(row["kind"] == "harvest"
                  and str(row["source"]).startswith("animals-harvest:")
                  for row in store.animal_log(limit=20)),
              str(store.animal_log(limit=2)))
        check("收获的经验按 msg 103 记在回写报告里", hrep.exp_inc == 2, str(hrep.exp_inc))
        again_h = apply_harvest_response(store, h_resp, plan=hp, sent_animals=(16,))
        check("收获幂等：同一份响应再应用被挡下（产物不重复加）",
              not again_h.ok and any("已经补过账" in e for e in again_h.errors)
              and int(store.table_rows("farm_warehouse_item",
                                       where={"category": 2, "item_id": 202001})[0]["count"]) == 1,
              str(again_h.errors))
        check("收完之后这只动物不再被挑中（已回到空闲）",
              16 not in [int(a["animal_id"]) for a in
                         pick_harvestable(animal_rows(store)[1], now_ms=now + 20000)[0]])

        # ---- 自动喂养一轮：缺饲料 → 饲料厂排产（**一锅 3 份**）----
        check("一锅饲料 = 3 份（配置表 quantity，203001/203002 都是 3）",
              feed_units(203001) == 3 and feed_units(203002) == 3,
              f"{feed_units(203001)} / {feed_units(203002)}")

        class _StubStore:
            """只读库存的假库（`fl.warehouse_count` 只用 `table_rows`）—— 自检造场景用。

            为什么不直接改真库：归档 JSON 里可能没有 `warehouses[category=1]` 这个父数组，
            `add_row` 会按设计**拒绝插入**（宁可不写，也不让「表 ↔ 归档」不一致）。
            这里只验「缺口 → 锅数」的算式，用假库最干净。
            """

            def __init__(self, stock: dict[tuple[int, int], int]) -> None:
                self.stock = dict(stock)

            def table_rows(self, table: str, snapshot_id=None, *, where=None, **_) -> list:
                where = where or {}
                key = (where.get("category"), where.get("item_id"))
                if table != "farm_warehouse_item" or key not in self.stock:
                    return []
                return [{"category": key[0], "item_id": key[1], "count": self.stock[key]}]

        stub_store = _StubStore({(1, 201001): 40, (1, 201002): 40,   # 小麦 / 玉米
                                 (1, 201003): 40})                   # 大豆

        class _StubFactory:
            """假饲料厂：空队列、默认 2 个槽位 —— 只验「缺口 → 锅数」的算式，不碰真数据。"""

            def __init__(self, capacity: int = 2, factory_id: int = 424242,
                         item_id: int = FEED_FACTORY_ITEM) -> None:
                self.id = factory_id
                self.item_id = item_id
                self.name = f"饲料厂(自检#{factory_id})"
                self.capacity = capacity
                self.products: list = []
                self.ready: list = []

            @property
            def free_slots(self) -> int:
                return self.capacity - len(self.products)

        p7, n7 = plan_feed_production(
            [{"feed_id": 203001, "missing": 7, "animals": 7, "name": "母鸡"}],
            _StubFactory(4), stub_store, level=99)      # 4 个槽位：不被槽位卡住
        check("缺 7 份 → 3 锅（ceil(7/3)，不是 7 锅）",
              len(p7) == 1 and p7[0].batches == 3 and p7[0].total == 9,
              str([(p.batches, p.yield_per) for p in p7]) + str(n7[:1]))
        check("排产说明里写清「每锅几份 / 共几份 / 缺口」",
              "每锅 3 份" in p7[0].describe() and "缺口 7 份" in p7[0].describe(),
              p7[0].describe())
        p1, _n1 = plan_feed_production(
            [{"feed_id": 203001, "missing": 1, "animals": 1, "name": "母鸡"}],
            _StubFactory(), stub_store, level=99)
        check("缺 1 份也排 1 锅（一次就是 3 份，不拆）",
              len(p1) == 1 and p1[0].batches == 1 and p1[0].total == 3,
              str([p.batches for p in p1]))
        p9, n9 = plan_feed_production(
            [{"feed_id": 203001, "missing": 30, "animals": 30, "name": "母鸡"}],
            _StubFactory(), stub_store, level=99)
        check("槽位不够时只排空位数（2 锅），并说明下一轮继续",
              len(p9) == 1 and p9[0].batches == 2
              and any("只排 2 锅" in note for note in n9),
              str([p.batches for p in p9]) + str(n9[:2]))
        p_lv, n_lv = plan_feed_production(
            [{"feed_id": 203002, "missing": 3, "animals": 3, "name": "奶牛"}],
            _StubFactory(), stub_store, level=1)
        check("等级不够不排产（牛饲料 Lv6，玩家 Lv1）",
              not p_lv and any("才能产" in note for note in n_lv), str(n_lv[:1]))

        # ---- 两座饲料厂：缺口分到两座厂一起产（2026-10-25 用户要求）----
        # 以前只取一座（`feed_factory`），第二座永远空着；第一座槽位满了就整轮排不上。
        two_a = _StubFactory(2, factory_id=510001)
        two_b = _StubFactory(2, factory_id=510002)
        picked = feed_factories([two_b, two_a], {203001})
        check("两座饲料厂都被挑出来（不再只取第一座）",
              len(picked) == 2 and {f.id for f in picked} == {510001, 510002},
              str([f.id for f in picked]))
        check("排序稳定：同优先级按工厂 id（不随传入顺序变）",
              [f.id for f in feed_factories([two_b, two_a], {203001})]
              == [f.id for f in feed_factories([two_a, two_b], {203001})],
              str([f.id for f in picked]))
        pd, nd = plan_feed_production(
            [{"feed_id": 203001, "missing": 12, "animals": 12, "name": "母鸡"}],
            [two_a, two_b], stub_store, level=99)     # 12 份 = 4 锅
        check("缺 12 份(4 锅) → 两座厂各 2 锅，并行开工",
              len(pd) == 2 and sum(p.batches for p in pd) == 4
              and {(p.factory.id, p.batches) for p in pd} == {(510001, 2), (510002, 2)},
              str([(p.factory.id, p.batches) for p in pd]))
        check("说明里写清「分到 2 座厂一起产」", any("一起产" in note for note in nd),
              str(nd))
        # 两座厂抢的是**同一个谷仓**：原料必须跨厂累计扣，不能每座厂各扣一遍
        _mats = [m for m in (fl.product_config(203001).get("material") or []) if m.get("id")]
        thin_store = _StubStore({(1, int(m["id"])): int(m.get("count") or 0) * 2
                                 for m in _mats})        # 每样原料都只够 2 锅
        thin_a = _StubFactory(2, factory_id=520001)
        thin_b = _StubFactory(2, factory_id=520002)
        pt, nt = plan_feed_production(
            [{"feed_id": 203001, "missing": 12, "animals": 12, "name": "母鸡"}],
            [thin_a, thin_b], thin_store, level=99)
        check("两座厂抢同一个谷仓：原料只够 2 锅 → 总共只排 2 锅（不重复扣）",
              sum(p.batches for p in pt) == 2, str([(p.factory.id, p.batches) for p in pt]))
        check("原料不够时说明写清「本轮只排 2 锅」",
              any("只排 2 锅" in note for note in nt), str(nt[:2]))

        # ---- 三量口径：需求 / 现有 / 在产 分别怎么参与「喂」与「排产」 ----
        class _BusyFactory(_StubFactory):
            """假饲料厂：队列里已经有 N 锅在产（`left_time>0`）—— 验「别重复排产」。"""

            def __init__(self, pots: int = 3, capacity: int = 6, item_id: int = 203001) -> None:
                super().__init__(capacity)
                self.growing = [{"product_id": 9000 + i, "item_id": item_id,
                                 "left_time": 120000 - i * 1000} for i in range(pots)]
                self.products = list(self.growing)

        busy = _BusyFactory(3)                 # 在产 3 锅 = 9 份鸡饲料；仓库 0
        q_busy = qty.measure(203001, 9, store=_StubStore({}), factories=[busy],
                             category=FEED_CATEGORY)
        check("三量：需求 9 / 现有 0 / 在产 3 锅(9 份) → 还差 0（不重复排产）",
              q_busy.short == 0 and q_busy.producing == 9, q_busy.describe())
        can, missing = split_feed_plan(9, 1, q_busy)
        check("三量：在产不能喂 → 现在能喂 0 只", can == 0, (can, missing))
        p_zero, _n_zero = plan_feed_production(
            [{"feed_id": 203001, "missing": missing, "animals": 0, "name": "母鸡"}],
            busy, _StubStore({}), level=99)
        check("三量：缺口 0 → 排产函数一锅都不排", not p_zero, str(p_zero))

        half = _BusyFactory(1)                 # 在产 1 锅 = 3 份
        q_half = qty.measure(203001, 9, store=_StubStore({(2, 203001): 3}),
                             factories=[half], category=FEED_CATEGORY)
        can2, missing2 = split_feed_plan(9, 1, q_half)
        check("三量：现有 3 + 在产 3 / 需求 9 → 能喂 3 只、还差 3 份",
              (can2, missing2) == (3, 3), (can2, missing2))
        p_half, _n_half = plan_feed_production(
            [{"feed_id": 203001, "missing": missing2, "animals": 3, "name": "母鸡"}],
            _StubFactory(4), _StubStore({(1, 201001): 40, (1, 201002): 40}), level=99)
        check("三量：还差 3 份 → 只排 1 锅（不是 3 锅）",
              len(p_half) == 1 and p_half[0].batches == 1, str([p.batches for p in p_half]))
        check("三量：文案写清「现有 0 / 在产 9 / 等它到货」",
              "现有 0" in q_busy.describe() and "在产 9" in q_busy.describe()
              and "到货" in q_busy.describe(), q_busy.describe())

        # 集成：真快照上跑一轮（只读，不执行）
        rnd = plan_auto_round(store, now_ms=now)
        check("自动喂养一轮能在真快照上出计划（不抛、说明齐全）",
              isinstance(rnd.notes, list) and isinstance(rnd.produces, list),
              f"喂 {len(rnd.feeds)} / 产 {len(rnd.produces)}")
        # **动物产物待收**：只有「待收」没有「空闲」时也必须算「有活干」。
        # 2026-10-18 的真事故：11 只动物产物到点 17 小时，`plan_auto_round` 因为
        # 「没有空闲动物」直接返回空计划 → 产物永远进不了仓库 → 订单缺牛奶/鸡蛋补不上。
        _only = AutoRound(animal_harvest=[HarvestPlan(product_id=202001,
                                                      animals_rows=[ready, stale])])
        check("自动一轮：只有待收动物也不算无事可做（empty=False、requests=1）",
              not _only.empty and _only.requests == 1
              and "先收动物产物" in _only.describe()[0],
              f"{_only.requests} ｜ {_only.describe()}")
        check("自动喂养：排产的都是「整锅」口径（total ≥ 缺口，且 = 锅数×3）",
              all(p.total >= p.need and p.total == p.batches * p.yield_per
                  for p in rnd.produces),
              str([(p.need, p.batches, p.total) for p in rnd.produces]))
        check("自动喂养：喂的计划不会超过可喂/可负担的数量",
              all(p.count >= 1 and p.feed_need >= 1 for p in rnd.feeds),
              str([(p.count, p.feed_need) for p in rnd.feeds]))

        # --- 货仓「满」不能把收货整批判死（2026-10-18 自锁死循环）---
        # 现场：货仓 74/75、11 只动物待收 3 小时。整批跳过 → 产物收不进 →
        # 动物不能喂 → 21 份鸡饲料吃不掉继续占仓 → 仓永远满。要「有 1 格收 1 只」。
        class _RoomStore:
            """只回答容量与占用的假库（`trim_to_room` 只问这两件事）。"""

            def __init__(self, cap: int, used: int) -> None:
                self._cap, self._used = cap, used

            def scalars(self):
                return {0: {"crops_capacity": self._cap, "goods_capacity": self._cap}}

            def table_rows(self, name, where=None):
                if name != "farm_warehouse_item":
                    return []
                return [{"item_id": 203001, "count": self._used,
                         "category": PRODUCT_CATEGORY}]

        def _round(groups: dict[int, int]) -> AutoRound:
            out = AutoRound()
            out.animal_harvest = [
                HarvestPlan(product_id=pid,
                            animals_rows=[{"animal_id": 900000 + pid * 10 + i,
                                           "animal_item_id": 104001,
                                           "yard_id": 1} for i in range(cnt)])
                for pid, cnt in groups.items()]
            return out

        one = _round({202001: 6, 202002: 5})
        trim_to_room(one, _RoomStore(75, 74), priority=[202002])
        check("货仓只剩 1 格 → 只收 1 只（不整批作废）",
              sum(p.count for p in one.animal_harvest) == 1,
              str([(p.product_id, p.count) for p in one.animal_harvest]))
        check("只剩 1 格时收的是**订单缺的那个**产物（牛奶，不是按 ID 先的鸡蛋）",
              [p.product_id for p in one.animal_harvest] == [202002],
              str([p.product_id for p in one.animal_harvest]))
        check("只剩 1 格时写明「其余等腾出空间再收」",
              any("等腾出空间再收" in n for n in one.notes), str(one.notes))

        zero = _round({202001: 6})
        trim_to_room(zero, _RoomStore(75, 75))
        check("货仓按件数已满 → 仍试收 1 只（服务端实测能收到 77/75，不本地判死）",
              sum(p.count for p in zero.animal_harvest) == 1, str(zero.notes))

        roomy = _round({202001: 6})
        trim_to_room(roomy, _RoomStore(75, 10))
        check("货仓空间够 → 一只都不裁",
              sum(p.count for p in roomy.animal_harvest) == 6, str(roomy.notes))

        # --- 收取只收到「仓库里给这件产物设的上限」（2026-10-19 用户要求）---
        class _PolicyStore(_RoomStore):
            """带逐物品策略与多件库存的假库（`trim_to_policy` 只问这两张表）。"""

            def __init__(self, stock_rows, policy_rows, *, cap: int = 75, used: int = 0) -> None:
                super().__init__(cap, used)
                self.stock_rows = list(stock_rows)
                self.policy_rows = list(policy_rows)

            def table_rows(self, name, where=None):
                if name != "farm_warehouse_item":
                    return []
                where = where or {}
                return [r for r in self.stock_rows
                        if all(r.get(k) == v for k, v in where.items())]

            def item_policies(self, category=None):
                return [r for r in self.policy_rows
                        if category is None or r.get("category") == category]

        capped = _round({202001: 5, 202002: 4, 202003: 3})
        trim_to_policy(capped, _PolicyStore(
            [{"item_id": 202001, "category": 2, "count": 18},
             {"item_id": 202002, "category": 2, "count": 30}],
            [{"item_id": 202001, "category": 2, "max_count": 20},
             {"item_id": 202002, "category": 2, "max_count": 20}]))
        got = {p.product_id: p.count for p in capped.animal_harvest}
        check("上限 20、现有 18、可收 5 → **只收 2 只**（不是全收）",
              got.get(202001) == 2, str(got))
        check("已经到/超上限（现有 30 > 上限 20）→ 一只都不收",
              202002 not in got, str(got))
        check("没设策略的产物 → 视同不限，照收 3 只",
              got.get(202003) == 3, str(got))
        check("上限截断写清原因（现有 / 上限 / 留下几只）",
              any("仓库上限 20" in n and "只收 2 只" in n for n in capped.notes),
              str(capped.notes))
        check("到上限的产物也写明「先不收」",
              any("已经到仓库上限" in n for n in capped.notes), str(capped.notes))

        unlimited = _round({202001: 5})
        trim_to_policy(unlimited, _PolicyStore(
            [{"item_id": 202001, "category": 2, "count": 70}],
            [{"item_id": 202001, "category": 2, "max_count": 0}]))
        check("上限 = 0 表示不限（与仓库页口径一致）→ 5 只全收",
              sum(p.count for p in unlimited.animal_harvest) == 5, str(unlimited.notes))

        no_policy = _round({202001: 5})
        trim_to_policy(no_policy, _PolicyStore(
            [{"item_id": 202001, "category": 2, "count": 70}], []))
        check("一件策略都没有 → 不拦收货（不能因为没设策略把产物闷在栏里）",
              sum(p.count for p in no_policy.animal_harvest) == 5, str(no_policy.notes))

        _blocked_full = harvest_precheck(
            HarvestPlan(product_id=202001, animals_rows=[ready]),
            animals=[ready], yards=yards, store=_RoomStore(75, 75))
        check("仓满不再阻塞收货（容量交给服务端裁决，回 20007 才退避）",
              not any("货仓" in b for b in _blocked_full), str(_blocked_full))
    finally:
        for item in sorted(tmp.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            tmp.rmdir()
        except OSError:
            pass

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 配置源 {catalog.DEFAULT_CATALOG.name}")
    for failure in failures:
        print(f"  ✗ {failure}")
    return 0 if not failures else 1


# ============================================================================
# 七、命令行
# ============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        description="恋人空间动物喂养（本地校验 + 可 dry-run）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("命令清单")[-1])
    parser.add_argument("--db", default=str(paths.DB_PATH),
                        help="SQLite 文件路径")
    parser.add_argument("--no-db", action="store_true", help="不读/不写数据库（只看，不回写）")
    parser.add_argument("--refresh", action="store_true", help="先取一份最新 panorama 再算（只读接口）")
    parser.add_argument("--all", action="store_true", help="喂**所有**可喂（idle）的动物")
    parser.add_argument("--harvest", action="store_true",
                        help="改收产物（animals/harvest）：收所有「有产物待收」的动物，"
                             "同样可用 --yard-id/--animal-id 收窄")
    parser.add_argument("--yard-id", action="append", default=[], help="只喂这些栏里的动物（可重复）")
    parser.add_argument("--animal-id", action="append", default=[], help="只喂这些动物（可重复）")
    parser.add_argument("--max-animals", type=int, default=DEFAULT_MAX_ANIMALS,
                        help=f"单次最多喂几只（默认 {DEFAULT_MAX_ANIMALS}）")
    parser.add_argument("--max-batches", type=int, default=DEFAULT_MAX_BATCHES,
                        help=f"单次最多发几条请求（默认 {DEFAULT_MAX_BATCHES}，一条 = 一个物种）")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="相邻两条请求的间隔秒数")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="单条请求超时秒数")
    parser.add_argument("--send", action="store_true", help="真发（不加就是 dry-run）")
    parser.add_argument("--raw", action="store_true", help="打印请求/响应原文")
    parser.add_argument("--json", action="store_true", help="打印响应 JSON（原始）")
    parser.add_argument("--token", help="覆盖 access_token（默认从本地凭证取）")
    parser.add_argument("--fv", help="覆盖 fv（默认 3091）")
    parser.add_argument("--use-proxy", action="store_true", help="走系统代理（抓包时用）")
    parser.add_argument("--force-refresh", action="store_true",
                        help="强制刷新：--refresh 被采集节流拦住时也照发（**不跳**时/日配额与安静时段）")
    parser.add_argument("--apply-response", metavar="FILE", help="离线补账：把落盘的响应回写数据库")
    parser.add_argument("--force", action="store_true", help="补账时忽略幂等键，强制再应用一次")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = open_store(Path(args.db), no_db=args.no_db)
    try:
        if args.apply_response:
            return cmd_apply_response(store, args)

        yards, animals, base_ms, origin = current_animals(
            store, refresh=args.refresh, token=args.token, fv=args.fv,
            timeout=args.timeout, use_proxy=args.use_proxy,
            force_refresh=args.force_refresh)
        print_overview(yards, animals, origin, base_ms, store)

        if args.harvest:
            return cmd_harvest(store, args, yards, animals, base_ms)

        picked, notes = pick_animals(animals, yard_ids=tuple(args.yard_id),
                                     animal_ids=tuple(args.animal_id), all_idle=args.all,
                                     max_animals=args.max_animals)
        for note in notes:
            print("  · " + note)
        if not picked:
            print("\n没有可喂的动物，退出（只读，什么都没改）。")
            return 0

        plans, group_notes = group_by_product(picked, max_batches=args.max_batches)
        for note in group_notes:
            print("  · " + note)
        if not plans:
            print("\n没有可发的请求，退出。")
            return 0

        print("")
        for plan in plans:
            print("计划：" + plan.describe())

        # ---- 前置校验（本地，全部来自库 + 配置表；任一不过就一条都不发）----
        problems: list[str] = []
        for plan in plans:
            problems += [f"[{plan.product_id}] {p}" for p in
                         precheck(plan, animals=animals, yards=yards, store=store,
                                  base_ms=base_ms)]
        if problems:
            print("\n✗ 前置校验未通过（**没有发出任何请求**）：")
            for problem in problems:
                print("  - " + problem)
            print("  提示：饲料不够就先收/产饲料；状态不对就先 --refresh 再核对。")
            return 2

        print(f"\n准备发 {len(plans)} 条喂养请求（每条新 ts / 新签名；不重试）："
              f"{len(picked)} 只动物，{'真发' if args.send else 'dry-run'}")

        ok_batches = 0
        for index, plan in enumerate(plans, 1):
            batch = plan_batch(plan, token=args.token, fv=args.fv)
            verify_batch(batch, token=args.token, fv=args.fv)
            print(f"\n── 第 {index}/{len(plans)} 条  {plan.cfg.get('name') or plan.species_id}"
                  f"  {plan.count} 只 → 产物 {plan.product_id}  ts={batch.ts}")
            print(f"   明文 d = {batch.signing_payload}")
            if args.raw:
                print(boxed("原始请求", batch.request_text))
            else:
                print(f"   body   = {batch.body}")
            if not args.send:
                continue
            try:
                request_text, response_text, status, payload, req_path, resp_path = send_batch(
                    batch, timeout=args.timeout, use_proxy=args.use_proxy)
            except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
                print(f"\n✗ 第 {index} 条请求失败（已停止，不重试）：{type(error).__name__}: {error}")
                return 1
            if args.raw:
                print(boxed("原始响应", response_text))
            if args.json:
                print(payload)
            try:
                response_doc = json.loads(payload)
            except json.JSONDecodeError:
                print(f"✗ 第 {index} 条响应不是 JSON（{status}）：{payload[:200]} —— 已停止，未回写数据库")
                return 1
            code = response_doc.get("result") if isinstance(response_doc, dict) else None
            if status != 200 or code != 1:
                print(f"✗ 第 {index} 条未被受理（HTTP {status} result={code}）—— "
                      "已停止，不重试、未回写数据库")
                print(f"   请求原文：{req_path}\n   响应原文：{resp_path}")
                return 1
            print(f"   ← HTTP {status} ｜ 已落盘 {req_path.name} / {resp_path.name}")
            report = apply_feed_response(store, response_doc, plan=plan,
                                         sent_animals=tuple(plan.ids),
                                         source=f"{SOURCE_PREFIX}:{batch.ts}",
                                         note=f"{plan.cfg.get('name') or ''} ×{plan.count} 只")
            for line in report.lines():
                print(line)
            print("   " + report.summary())
            if not report.ok:
                print("   ⚠ 喂养已被服务端受理，但数据库回写有报错 —— 上面的 ✗ 逐条看；"
                      "可稍后 --apply-response 用落盘的响应补账。")
                print(f"   落盘响应：{resp_path}")
            else:
                ok_batches += 1
            if index < len(plans) and args.delay:
                time.sleep(args.delay)

        if not args.send:
            print("\n[dry-run] 未发送。确认无误后加 --send。")
        else:
            print(f"\n完成 {ok_batches}/{len(plans)} 条（逐条新 ts / 新签名，无重试）。"
                  "看板里点「⟳ 获取最新数据」即可看到动物进入生产。")
        return 0 if (not args.send or ok_batches == len(plans)) else 1
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    raise SystemExit(main())
