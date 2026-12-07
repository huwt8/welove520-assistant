#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓库库存策略 + 订单自动规则（2026-10-17）

三件事，一层比一层靠近「真的动手」：

1. **配置**（存库，不挂快照）
   * `item_policy`：每件物品一行 —— 下限 / 上限 / 是否自动生产 / 是否自动出售；
   * `meta['order.rules.*']`：订单自动删除规则（黑名单、最长可等小时数、零库存规则）。

2. **计划**（纯函数，零发包）
   * `plan_production(...)`：按「订单缺货」或「低于下限」算出该排几锅、该种几块地；
   * `plan_sales(...)`：按「高于上限」算出该卖什么、卖多少；
   * `judge_order(...)`：这单该不该自动删（三条规则 + 生产耗时估算）。

3. **执行**（唯一发包处，每次一条、带抖动）
   * `run_tasks(...)`：工厂排产 / 农田补种；
   * `sell_items(...)`：`market/sale` 出售。

口径（与客户端一致）：

* **谷仓 = category 1**（201xxx 农产品/作物），**货仓 = category 2**（202/203/204 与 90xxxx）；
* 其余分类（3/13…）是活动/装饰道具，不进策略、不监控；
* 生产耗时来自配置表：工厂产物 `time_produce`（秒）+ `material` 配方，作物 `time_produce` + `quantity`（每块地收几个）。

安全纪律（与 `lover_auto` / `lover_pace` 同一套）：

* 计划永远**先减库存再排产**，同一轮里不会把同一份原料算两遍；
* 单轮任务数有上限（`DEFAULT_MAX_TASKS`），每次发送之间随机抖动；
* 估不出耗时（缺工厂/缺空地/原料不可生产）时**不删单**，只给说明 —— 宁可留着也别误删。
"""
from __future__ import annotations

import functools
import json
import math
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import catalog
import credentials
import factory_lover as fl
import lover_api
import lover_journal as journal
import plant_lover_crops as pl
import quantity as qm   # 需求量 / 现有量 / 正在生产量的唯一口径（别在这里另算一套）

HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
OUT_DIR = paths.RESPONSES_DIR

# ---------------------------------------------------------------------------
# 一、常量：仓库分类 / 订单规则 / 默认策略
# ---------------------------------------------------------------------------

KIND_BARN = "barn"
KIND_STORE = "store"
KIND_LABELS = {KIND_BARN: "谷仓", KIND_STORE: "货仓"}
KIND_OF_CATEGORY = {1: KIND_BARN, 2: KIND_STORE}
CATEGORY_OF_KIND = {KIND_BARN: 1, KIND_STORE: 2}
CATEGORY_LABELS = {1: "谷仓（农产品）", 2: "货仓（物品）"}

META_BLACKLIST = "order.rules.blacklist"      # JSON 数组：[item_id, ...]
META_MAX_HOURS = "order.rules.max_hours"      # 浮点：预计生产超过这么多小时就删单
META_DELETE_ZERO = "order.rules.delete_zero"  # "1"/"0"：库存 0 且不自动生产就删单
META_HIDDEN = "warehouse.hidden"              # JSON 数组：被「移出监控」的物品
                                              # （有库存也不再自动冒回清单）

DEFAULT_MAX_HOURS = 2.0
MIN_MAX_HOURS = 0.5
MAX_MAX_HOURS = 24.0
HOURS_STEP = 0.5

#: 这 6 件由「鱼饵垂钓」页（`farm_fishery`）专管：诱饵 206001~3 在鱼饵厂排产、
#: 海鲜 207001~3 靠 `fishery/fish` 垂钓。**通用补货 / 订单排产一律不碰它们** ——
#: 「熊猫垂钓大师」不是普通工厂，对它发 `factory/produce` 服务端不会按预期受理；
#: 而诱饵若两边都排，会各排一锅抢同一个厂位（`20003 生产栏位已满`）。
FISHERY_ITEM_IDS: frozenset[int] = frozenset(
    {206001, 206002, 206003, 207001, 207002, 207003})

#: 饲料厂：它做的 5 种**饲料**在监控上归「养殖」页（不是货仓的工厂品）。
FEED_FACTORY = 105001

#: 逐物品监控的**分区**（2026-10-29 用户给的分类表：不要把全部物品堆在同一处）。
#: `key` 只在这里定义一次，页面、提示、测试都引用它。
MONITOR_GROUPS: dict[str, str] = {
    "crops": "种植 · 农田作物（谷仓）",
    "orchard": "果树 / 花丛产物（谷仓）",
    "apiary": "养蜂 · 蜂糖（谷仓）",
    "animals": "养殖（饲料 + 产物）",
    "factory": "工厂产品（货仓）",
    "fishery": "鱼饵 / 海鲜（鱼饵垂钓页）",
    "other": "其它（配置表查不到产线）",
}

#: 每个页面负责哪几个分区 —— **一个物品只出现在一页**，不再有一份「全集清单」。
MONITOR_PAGE_SCOPES: dict[str, tuple[str, ...]] = {
    "barn": ("crops",),
    "orchard": ("orchard", "apiary"),
    "yards": ("animals",),
    "goods": ("factory", "other"),
    "fishery": ("fishery",),
}


@functools.lru_cache(maxsize=8192)
def _monitor_group_cached(cat_id: int, item_id: int) -> str:
    """`monitor_group` 的缓存体（配置静态、判定纯函数）。"""
    import item_graph

    if item_id in FISHERY_ITEM_IDS:
        return "fishery"
    made = item_graph.producers(item_id)
    kinds = [one.kind for one in made]
    if "crop" in kinds:
        return "crops"
    if "tree" in kinds:
        return "orchard"
    if "hive" in kinds:
        return "apiary"
    if "factory" in kinds:
        owner = next((one for one in made if one.kind == "factory"), None)
        if owner is not None and int(getattr(owner, "building_id", 0) or 0) == FEED_FACTORY:
            return "animals"            # 饲料：饲料厂做的，但监控归养殖页
        return "factory"
    if "animal" in kinds:
        return "animals"
    return "other"


def monitor_group(item_id: object) -> str:
    """这件东西的监控归哪一页 → `MONITOR_GROUPS` 的 key。

    口径**按 `item_graph.producers()` 的产线种类分**，不写死 id 段 —— 配置表加了新作物 /
    新树 / 新工厂品，分区自动跟上。判定顺序与 `_producer_of`（页面侧）一致：
    crop > tree > hive > factory > animal，最后兜底 `other`。

    ⚠ 为什么不能只按 `category` 分：`category=1` 里混着**种出来的**（小麦）、**摘下来的**
    （苹果）和**养的**（蜂糖）三种，`category=2` 里混着工厂品、饲料、海鲜 —— 用户要的正是
    「按谁产的分开管」，而不是按仓库分类号。
    """
    iid = num(item_id)
    if iid is None:
        return "other"
    try:
        return _monitor_group_cached(id(catalog.get_catalog()), int(iid))
    except Exception:  # noqa: BLE001 —— 分类算不出来只影响「放哪一页」，不能炸
        return "other"

#: 一轮最多删几单。老值是 **2**，而订单板有 7 个槽、删掉一单服务端还会在同一槽位
#: 换一张新单（可能又命中名单）—— 于是「名单里的东西」永远删不完，用户看到的就是
#: 「明明命中名单却没删」。现在默认 6；**名单命中**的单不受这个数限制（最多 7 槽）。
MAX_DELETE_PER_ROUND = 6
MAX_DELETE_HARD_CAP = 7

#: 排产被服务端「合理拒绝」的返回码 —— 不算失败，只记 notes。
#: 20003 生产栏位已满 / 20007 仓库满 / 20083 建造还未完成。
#: 以前这些会进 `errors`，把一整轮订单记成失败 → 通道退避 2 分钟起 → 删单与提交被拖慢。
BENIGN_PRODUCE_CODES = frozenset({20003, 20007, 20083})

# 每件物品的种子默认值（`seed_policies` 用）：自动开关默认**关**，
# 免得刚装好就自己排产；上限给一个不压满仓的数。
DEFAULT_LIMITS = {1: (5, 40), 2: (3, 20)}

DEFAULT_MAX_TASKS = 6          # 单轮最多排几个任务（工厂一锅 / 农田一批都算一个）
DEFAULT_MAX_FIELDS = 36        # 单轮最多补种几块地（与 plant_lover_crops 同口径）

#: `plan_production(demand_cap=...)` 的两种封顶口径
#: （`demand` 分支「这一轮最多为它排多少」）：
#: * `demand` —— 火车用：直接用缺口，**临时无视 `max_count`**。
#:   为什么要它：单节车厢可能一次要 6 件，而用户给这件物品填的上限只有 2；
#:   按上限排就永远凑不满这一节，火车会卡死在同一节车厢上（2026-10-19 用户要求）；
#: * `policy` —— 默认/订单用。**2026-11-19 起也不再按 `max_count` 截断**：
#:   `max_count` 是「别囤太多」的天花板，不是「订单缺货也不许做」。实测两号各有一批
#:   「上限 13、订单缺 15」的缺口，按上限排就永远差那 2 件，订单一直交不上。
#:   两个口径现在都按缺口排，参数保留只为兼容旧调用与日志语义。
DEMAND_CAP_POLICY = "policy"
DEMAND_CAP_DEMAND = "demand"
DEMAND_CAPS = (DEMAND_CAP_POLICY, DEMAND_CAP_DEMAND)

#: 补货的**天花板**（不是目标值）：`fill_target()` 会拿它给用户设的数封顶。
#: 完全不封顶会把原料一次烧光、仓里堆成同一件东西。
#: ⚠ 2026-10-19 用户明确纠正：「如果没设置上限就补到下限，**不要补到软顶**」——
#: 所以「没设上限」不再等于「补到 20」：有下限就补到下限，两样都没设就不补。
DEFAULT_FILL_CAP = 20

#: 补货目标：**上限优先 → 没上限用下限 → 都没设 = 0（不补）**，最后用软顶封顶。
#: 2026-10-19 实测的「重复种小麦 / 一直生产面包」是上界不一致造成的：
#: 小麦策略 max=11，补货却按全局 20 补；自动出售看到 14 > 11 就卖回 11；
#: 下一拍补货又觉得「才 11 < 20」再种 —— 日志里每分钟一对 `plant 201001` + `sale 201001`。
#: 面包同理（上限 2，却按 20 在生产）。目标与出售同一个数，这个循环自然消失。


def fill_target(item_id: object, cap: int = DEFAULT_FILL_CAP,
                policies_map: dict[int, "Policy"] | None = None) -> int:
    """这件东西该补到多少 —— **以用户设的数为目标，软顶只当天花板，绝不当目标**。

    优先级（2026-10-19 用户：「如果没设置上限就补到下限，不要补到软顶」）：

    * 设了**上限** → `min(软顶, max_count)`：和自动出售同一个上界，
      不会再「补到 20 → 卖回 11 → 再补种」；
    * 只设了**下限**（`max_count=0`）→ `min(软顶, min_count)`：够下限就停，
      不会因为「没填上限」就被顶到软顶去；
    * **上下限都没设** / 没有策略行 → **0**：不自动补。用户没提要求的东西，
      补货通道不去猜（以前会按软顶 20 硬补一堆）。
    """
    try:
        item = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    policy = (policies_map or {}).get(item)
    if policy is None:
        return 0
    ceiling = int(getattr(policy, "max_count", 0) or 0)
    floor = int(getattr(policy, "min_count", 0) or 0)
    target = ceiling if ceiling > 0 else floor
    if target <= 0:
        return 0
    return min(int(cap), target)

#: 饲料厂（`feed_lover_animals.FEED_FACTORY_ITEM`）。**补货通道不碰它**：
#: 饲料缺多少由养殖页「自动喂养」按空闲动物数算（一锅 3 份、一份喂一只），
#: 这里再排一次就是两份槽位 + 两份原料。两端用同一个 ID，别再各写一个魔数。
FEED_FACTORY_ITEM = 105001


def _is_feed_factory(item_id: object) -> bool:
    try:
        return int(item_id) == FEED_FACTORY_ITEM   # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False

#: 地块信息可不可信：快照超过这么久就**不再种/改地**。
#: 服务端对「种到已经种过的地」只回一句 `20006 农场状态错误` —— 拿旧库硬种，
#: 一轮 6 条 plant 全被拒，还白占一次发包额度（2026-10-18 实测）。
#: 工厂排产不受这条限制：它只带 factory_id + item_id，槽位由服务端校验。
#:
#: ⚠ 这个值必须 ≥「采集的平均间隔」，否则两条规则在数学上互斥：
#: 配额是 24 小时 60 次时，平均 24 分钟才取一次，而要求快照 ≤5 分钟才准种 ——
#: 结果就是**永远不种**（2026-10-19 实测：两个号的快照都在 13~25 分钟，
#: `plant_allowed=False`，空着几十块地却一条 plant 都不排）。
#: 采集改成「事件驱动」后更明显：没有失败就不会取数，快照只会越来越旧。
#: 2026-10-19 配额改为**每小时 60 次**（≈1 分钟一次）后，这条数学冲突已经消失；
#: 但「事件驱动」意味着没事件就不取数，快照仍可能放旧，阈值继续留着。
#:
#: 真正的可靠性不靠「快照多新」，而靠**自己的回写 + 20006 纠错**：
#: 每次种植/收割成功都会把地块状态写回库，所以「哪块地空着」是我们自己维护的事实；
#: 只有游戏里手动种过、或多设备同时玩才会对不上 —— 那时服务端回 20006，
#: `on_lane_done` 会立刻取一次数据对齐（并合并/退避），下一轮拿新地块再种。
#: 反过来，如果为了种地每 5 分钟取一次数，本小时的 60 次配额会被瞬间打光，
#: 之后连真正的失步都没额度对齐。所以这里给 2 小时（比任何合理挂机间隔都长）。
PLANT_MAX_SNAPSHOT_AGE_MS = 7_200_000


def snapshot_age_ms(store) -> int | None:
    """当前快照「多久以前采的」→ 毫秒；读不到就 `None`（当作不知道，不拦）。"""
    if store is None:
        return None
    try:
        snap = store.current_snapshot() or {}
    except Exception:  # noqa: BLE001 —— 读不到就当不知道
        return None
    taken = num(snap.get("taken_ms")) if isinstance(snap, dict) else None
    if taken is None:
        return None
    return max(0, int(time.time() * 1000) - int(taken))


def plant_allowed(store) -> bool:
    """现在能不能动地块（种 / 补种）—— 只看快照新不新鲜。"""
    age = snapshot_age_ms(store)
    return age is None or age <= PLANT_MAX_SNAPSHOT_AGE_MS
DEFAULT_DELAY = (3.0, 7.0)     # 两次写请求之间的随机间隔（秒）—— 别像机器
MAX_SELL_PER_ITEM = 999        # 单次出售上限（服务端按 count 收，给个防手滑上限）

ENDPOINT_SALE = "market/sale"
PATH_SALE = "/v1/game/farm/market/sale"
SOURCE_SALE = "sale"


def num(value: object) -> int | None:
    """宽松取整：`'12'` / `12.0` → 12；空/异常 → None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def name_of(item_id: object) -> str:
    return catalog.get_catalog().name(item_id) or str(item_id or "")


def label_of(item_id: object) -> str:
    """`小麦（201001）`：界面上既看得懂又对得上 ID（配置表缺名时只留 ID）。"""
    name = name_of(item_id)
    key = num(item_id)
    if not name or (key is not None and str(key) == name.strip()):
        return str(item_id or "")
    return f"{name}（{item_id}）"


def category_of(item_id: object) -> int | None:
    """道具属于哪个仓库分类（读配置表 `raw_config.category`）。"""
    entry = catalog.get_catalog().entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    return num(raw.get("category"))


def kind_of(item_id: object) -> str | None:
    return KIND_OF_CATEGORY.get(category_of(item_id) or -1)


# ---------------------------------------------------------------------------
# 二、配置：物品策略 + 订单规则
# ---------------------------------------------------------------------------

@dataclass
class Policy:
    """一件物品的库存策略。`configured=False` 表示库里还没有这一行（用默认值兜底）。"""

    item_id: int
    category: int = 2
    min_count: int = 0
    max_count: int = 0
    auto_produce: bool = False
    auto_sell: bool = False
    configured: bool = False

    @property
    def kind(self) -> str:
        return KIND_OF_CATEGORY.get(self.category, KIND_STORE)

    @property
    def name(self) -> str:
        return name_of(self.item_id)

    def describe(self) -> str:
        bits = [f"{self.name}（{self.category}）", f"下限 {self.min_count}", f"上限 {self.max_count}"]
        if self.auto_produce:
            bits.append("自动生产")
        if self.auto_sell:
            bits.append("自动出售")
        return " ｜ ".join(bits)


def policies(store, *, category: int | None = None) -> dict[int, Policy]:
    """读全部策略 → `{item_id: Policy}`（只含库里真的有的行）。"""
    if store is None:
        return {}
    out: dict[int, Policy] = {}
    for row in store.item_policies(category=category):
        item_id = num(row.get("item_id"))
        if item_id is None:
            continue
        out[item_id] = Policy(item_id=item_id,
                              category=num(row.get("category")) or 2,
                              min_count=num(row.get("min_count")) or 0,
                              max_count=num(row.get("max_count")) or 0,
                              auto_produce=bool(num(row.get("auto_produce"))),
                              auto_sell=bool(num(row.get("auto_sell"))),
                              configured=True)
    return out


def hidden_items(store) -> set[int]:
    """被「移出监控」的物品 —— 即使仓库里还有货，也不再自动出现在逐物品清单里。

    为什么需要单独记这个：清单的规则是「有策略的 + 有库存的」，
    光删策略行的话，**有库存的物品下一轮又会自己冒回来**（用户移出就白移了）。
    """
    if store is None:
        return set()
    try:
        values = json.loads(store.get_meta(META_HIDDEN) or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()
    return {int(x) for x in values if num(x) is not None}


def _save_hidden(store, values: set[int]) -> set[int]:
    store.set_meta(META_HIDDEN, json.dumps(sorted(values)))
    return set(values)


def hide_item(store, item_id: object) -> set[int]:
    """把物品记进「别再自动列出来」名单（移出监控时调用）。"""
    key = num(item_id)
    if store is None or key is None:
        return hidden_items(store)
    values = hidden_items(store)
    values.add(key)
    return _save_hidden(store, values)


def unhide_item(store, item_id: object) -> set[int]:
    """把物品从「别再列出来」名单里去掉（重新加入监控 / 手动保存策略时调用）。"""
    key = num(item_id)
    if store is None or key is None:
        return hidden_items(store)
    values = hidden_items(store)
    if key in values:
        values.discard(key)
        return _save_hidden(store, values)
    return values


def policy_of(store, item_id: object, *, category: int | None = None) -> Policy:
    """取一件物品的策略；库里没有就用默认值（自动开关关、上下限 0）。"""
    key = num(item_id) or 0
    row = store.item_policy(key) if store is not None else None
    cat = num((row or {}).get("category")) or category or category_of(key) or 2
    if not row:
        return Policy(item_id=key, category=cat)
    return Policy(item_id=key, category=cat,
                  min_count=num(row.get("min_count")) or 0,
                  max_count=num(row.get("max_count")) or 0,
                  auto_produce=bool(num(row.get("auto_produce"))),
                  auto_sell=bool(num(row.get("auto_sell"))),
                  configured=True)


def save_policy(store, item_id: object, *, category: int | None = None,
                min_count: object = None, max_count: object = None,
                auto_produce: object = None, auto_sell: object = None,
                note: str = "") -> Policy:
    """写一件物品的策略（只改传入的字段）。

    校验两条，避免把界面上的手滑写进库：
    * 下限不能大于上限（上限为 0 表示「不限」，此时不校验）；
    * 数量取整、负数按 0 记。
    """
    key = num(item_id)
    if key is None:
        raise ValueError("item_id 不是数字")
    cat = category or category_of(key) or 2
    current = policy_of(store, key, category=cat)
    low = max(0, num(min_count) if min_count is not None else current.min_count)
    high = max(0, num(max_count) if max_count is not None else current.max_count)
    if high and low > high:
        raise ValueError(f"下限 {low} 不能大于上限 {high}")
    store.save_item_policy(key, cat, min_count=low, max_count=high,
                           auto_produce=None if auto_produce is None else int(bool(auto_produce)),
                           auto_sell=None if auto_sell is None else int(bool(auto_sell)),
                           note=note)
    unhide_item(store, key)     # 手动保存过 = 用户要它回来（移出监控的反操作）
    return policy_of(store, key, category=cat)


def seed_policies(store, *, categories: tuple[int, ...] = (1, 2),
                  auto: bool = False, max_level: int | None = None) -> int:
    """按配置表把两个仓库里**用得上**的道具建成策略行（已存在的不动）→ 新建行数。

    只铺三类：当前有库存的 / 玩家等级已解锁的 / 订单正在要的 ——
    配置表里还有一百多个高等级活动产物，全铺出来界面没法用。

    默认 `auto=False`：只把清单铺出来，自动生产/出售仍然要玩家一件件打开。
    """
    if store is None:
        return 0
    existing = set(policies(store))
    added = 0
    for item_id in seed_candidates(store, max_level=max_level):
        if item_id in existing:
            continue
        category = category_of(item_id) or 2
        if category not in categories:
            continue
        low, high = DEFAULT_LIMITS.get(category, (0, 0))
        store.save_item_policy(item_id, category, min_count=low, max_count=high,
                               auto_produce=int(auto), auto_sell=0,
                               note="默认策略（seed）")
        added += 1
    return added


@functools.lru_cache(maxsize=64)
def _catalog_items_cached(cat_id: int, category: int, max_level: int | None) -> tuple[int, ...]:
    """`catalog_items` 的记忆化内核（遍历整张配置表，一次 ~1.7ms）。

    ⚠ 2026-11-27 实测：一次页面渲染里 `catalog_items` 被调 **30 次**，
    每次都把 2000+ 条产物扫一遍 → 单页 50ms、18 页加起来几百毫秒。
    它只取决于「配置表对象 + 分类 + 等级」，配置表是进程内单例（`catalog._CACHE`），
    所以用 `id(配置表)` 当键就够：换表（换文件）时 id 变，缓存自然失效。
    """
    cat = catalog.get_catalog()
    out: list[int] = []
    for item_id, entry in (cat.products or {}).items():
        raw = (entry or {}).get("raw_config") or {}
        if num(raw.get("category")) != category:
            continue
        if max_level is not None:
            unlock = num(raw.get("level_unlock")) or 0
            if unlock > int(max_level):
                continue
        out.append(int(item_id))
    return tuple(sorted(out))


def catalog_items(category: int, *, max_level: int | None = None) -> list[int]:
    """配置表里属于某个仓库分类的道具（可按「已解锁」过滤）。

    `max_level` 给玩家等级时，只留 `level_unlock <= max_level` 的道具 ——
    配置表里有 100+ 个高等级/活动产物，全铺出来既没用也把界面撑爆。

    结果按（配置表, 分类, 等级）记忆化，返回的是**列表副本**（调用方可以随便改）。
    """
    return list(_catalog_items_cached(id(catalog.get_catalog()), int(category),
                                      None if max_level is None else int(max_level)))


def seed_candidates(store, *, max_level: int | None = None) -> list[int]:
    """「全部存成策略行」候选：当前有库存的 + **已解锁**的 + 订单要的。

    注意它**不是**「逐物品清单」的口径 —— 清单默认就是两仓全集（见
    `lover_actions.warehouse_rows`）。这个函数只用来决定「一键落库」时先写哪些行，
    免得把 100 多件还没解锁、也不在订单里的道具一次性写进库。
    """
    if store is None:
        return []
    level = max_level if max_level is not None else pl.level_of(store)
    chosen: set[int] = set()
    for category in (1, 2):
        chosen.update(catalog_items(category, max_level=level))
    chosen.update(item for item, count in stock(store).items() if count > 0)
    for row in store.order_board():
        for item in row.get("items") or []:
            item_id = num(item.get("item_id"))
            if item_id is not None:
                chosen.add(item_id)
    return sorted(item for item in chosen if category_of(item) in (1, 2))


def unlock_level(item_id: object) -> int | None:
    """这件道具的解锁等级（配置表 `raw_config.level_unlock`；查不到就 None）。"""
    entry = catalog.get_catalog().entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    return num(raw.get("level_unlock"))


def monitor_candidates(store, *, max_level: int | None = None,
                       include_locked: bool = True) -> list[int]:
    """「可选物品」全集的候选：配置表里两仓的全部道具（含 0 库存 / 未解锁）

    （2026-10-29 起 `lover_actions.monitor_rows` 会再按 `monitor_group` 分到各页面，
    鱼饵/海鲜在这里就被剔掉了。）
    + 被移出监控的 + 现在有库存的。

    **2026-10-19 起语义变了**：逐物品清单本身就是这个全集（减去被移出的），所以
    界面上的「加回监控」下拉只用得上「被移出的那部分」——
    `lover_actions.warehouse_rows` 拿它减掉 `known` 得到。这个函数保留下来的原因：
    ① 兜住「配置表里没有、但库里有策略行/有货」的老道具 / 活动道具；
    ② `include_locked=False` 仍可用于「只要能搞到的」。

    历史上它解决的问题（值得记住）：`seed_candidates` 只挑「已解锁 / 有库存 / 订单要的」，
    于是「还没种过、等级还没到」的道具在界面上**完全不存在** —— 想先给它设个上下限
    （比如提前给 Lv13 的薰衣草排产）就无从下手。界面是调试台，宁可列出来标上
    「※未解锁(Lv13)」，也别假装这件道具不存在；真正拦下来的是保存/生产时的校验。
    """
    if store is None:
        return []
    chosen = set(seed_candidates(store, max_level=max_level))
    hidden = hidden_items(store)
    chosen |= hidden
    if include_locked:
        for category in (1, 2):
            chosen.update(catalog_items(category, max_level=None))
    by_cat = stock_by_category(store)
    stocked: set[int] = set()
    for category in (1, 2):
        stocked |= {item for item, count in (by_cat.get(category) or {}).items() if count > 0}
    chosen |= stocked
    # 分类只用作「这是不是仓库道具」的门槛；配置表里查不到分类但有库存 /
    # 被移出过的，照样放进下拉（保存时会按库存分类落到对应仓库）。
    # 鱼饵 / 海鲜归「鱼饵垂钓」页（`FISHERY_ITEM_IDS`）：既不在谷仓清单里，
    # 也不该出现在「加回监控」下拉里（加回来了也没人给它排产/垂钓）。
    return sorted(item for item in chosen
                  if item not in FISHERY_ITEM_IDS
                  and (category_of(item) in (1, 2) or item in hidden or item in stocked))


def candidate_hint(item_id: object, stock_now: dict[int, int] | None = None,
                   *, level: int | None = None) -> str:
    """下拉标签的后缀：`· 现有 3`、`※未解锁(Lv13)`。

    与农田/工厂的下拉保持同一套写法（那边也是「列全部 + 标未解锁」），
    用户不用为每个页面学一套规矩。
    """
    parts: list[str] = []
    count = (stock_now or {}).get(int(num(item_id) or 0), 0)
    if count:
        parts.append(f"· 现有 {count}")
    unlock = unlock_level(item_id)
    if level is not None and unlock is not None and unlock > int(level):
        parts.append(f"※未解锁(Lv{unlock})")
    return (" " + " ".join(parts)) if parts else ""


def rules(store) -> dict:
    """读订单自动删除规则 → `{"blacklist": [...], "max_hours": 2.0, "delete_zero": True}`。"""
    if store is None:
        return {"blacklist": [], "max_hours": DEFAULT_MAX_HOURS, "delete_zero": True}
    raw = store.get_meta(META_BLACKLIST) or "[]"
    try:
        blacklist = [int(x) for x in json.loads(raw)]
    except (TypeError, ValueError, json.JSONDecodeError):
        blacklist = []
    try:
        max_hours = float(store.get_meta(META_MAX_HOURS) or DEFAULT_MAX_HOURS)
    except (TypeError, ValueError):
        max_hours = DEFAULT_MAX_HOURS
    max_hours = min(MAX_MAX_HOURS, max(MIN_MAX_HOURS, max_hours))
    delete_zero = (store.get_meta(META_DELETE_ZERO) or "1") != "0"
    return {"blacklist": sorted(set(blacklist)), "max_hours": max_hours,
            "delete_zero": delete_zero}


def save_rules(store, *, blacklist: object = None, max_hours: object = None,
               delete_zero: object = None) -> dict:
    """写订单规则（只改传入的字段）。`max_hours` 会被夹到 0.5~24。"""
    if store is None:
        raise ValueError("没有数据库，无法保存订单规则")
    if blacklist is not None:
        values = sorted({int(x) for x in blacklist if num(x) is not None})
        store.set_meta(META_BLACKLIST, json.dumps(values))
    if max_hours is not None:
        try:
            hours = float(max_hours)
        except (TypeError, ValueError):
            raise ValueError("max_hours 不是数字") from None
        hours = min(MAX_MAX_HOURS, max(MIN_MAX_HOURS, hours))
        store.set_meta(META_MAX_HOURS, f"{hours:g}")
    if delete_zero is not None:
        store.set_meta(META_DELETE_ZERO, "1" if delete_zero else "0")
    return rules(store)


def add_blacklist(store, item_id: object) -> dict:
    """把一件物品加进「见到就删单」名单。"""
    current = rules(store)["blacklist"]
    key = num(item_id)
    if key is None:
        raise ValueError("item_id 不是数字")
    if key not in current:
        current.append(key)
    return save_rules(store, blacklist=current)


def remove_blacklist(store, item_id: object) -> dict:
    """把一件物品移出名单。"""
    key = num(item_id)
    return save_rules(store, blacklist=[x for x in rules(store)["blacklist"] if x != key])


# ---------------------------------------------------------------------------
# 三、库存事实：现有量 / 容量 / 在产
# ---------------------------------------------------------------------------

def stock(store) -> dict[int, int]:
    """仓库现有库存 → `{item_id: count}`（跨分类求和，与客户端判定同口径）。"""
    if store is None:
        return {}
    out: dict[int, int] = {}
    for row in store.table_rows("farm_warehouse_item"):
        item_id = num(row.get("item_id"))
        if item_id is None:
            continue
        out[item_id] = out.get(item_id, 0) + int(num(row.get("count")) or 0)
    return out


def stock_by_category(store) -> dict[int, dict[int, int]]:
    """按仓库分类拆开的库存 → `{category: {item_id: count}}`。"""
    if store is None:
        return {}
    out: dict[int, dict[int, int]] = {}
    for row in store.table_rows("farm_warehouse_item"):
        item_id, category = num(row.get("item_id")), num(row.get("category"))
        if item_id is None or category is None:
            continue
        out.setdefault(category, {})[item_id] = (int(num(row.get("count")) or 0))
    return out


def capacity(store) -> dict[int, int]:
    """两个仓库的容量（基础段标量 `crops_capacity` / `goods_capacity`）。

    `Store.scalars()` 是按段分组的 `{seg_index: {...}}`，这里统一拍平再取。
    """
    scalars: dict = {}
    if store is not None:
        for segment in (store.scalars() or {}).values():
            scalars.update(segment or {})
    out: dict[int, int] = {}
    for category, key in ((1, "crops_capacity"), (2, "goods_capacity")):
        value = num(scalars.get(key))
        if value is not None:
            out[category] = value
    return out


def usage(store) -> dict[int, dict]:
    """库存占用概况 → `{category: {used, capacity, ratio, kinds}}`。"""
    caps = capacity(store)
    by_cat = stock_by_category(store)
    out: dict[int, dict] = {}
    for category in (1, 2):
        items = by_cat.get(category, {})
        used = sum(int(v) for v in items.values())
        cap = caps.get(category)
        out[category] = {"used": used, "capacity": cap,
                         "ratio": (used / cap) if cap else None,
                         "kinds": len([v for v in items.values() if v > 0])}
    return out


def factory_list(store) -> list:
    """当前快照的工厂（带在产队列）—— 计划与估算共用一份。"""
    return fl.load_factories(store) if store is not None else []


def free_fields(store) -> list[dict]:
    """当前快照的空地（`plant_item_id == -1`）。"""
    if store is None:
        return []
    return [row for row in store.table_rows("farm_field") if pl.is_empty(row)]


def field_total(store) -> int:
    """地块总数（含已种的）。

    估「再生产 qty 个作物要多久」必须用**总产能**：空地数只能回答「现在立刻能种几块」，
    地全种满时它会变成 0 —— 老逻辑据此判「估不出」，于是「剩余生产时间 > n 小时」
    的规则对「地满了」的单永远不生效。总地块数才是「这茬收完再种」的真实产能。
    """
    if store is None:
        return 0
    return len(store.table_rows("farm_field"))


def field_still_growing(row: dict, *, now_ms: int | None = None) -> bool:
    """这块地**还在长**吗（未成熟）—— 与收获判定同源，不看不会自己走的 `left_time`。

    `left_time` 是「那次写入那一刻」的剩余量：种下时写满（玉米 300000），之后不采集
    就永远停在 300000。拿它当「还在长」的判据，一块 5 小时前就该熟的地会一直被算进
    **在产量**（`pending`）→ 排产时把它减掉 → `plan_production` 觉得「够吃」不再补种，
    这正是「库存监控自动生产无效」的一条隐蔽来源。

    可靠判据与 `lover_tick.field_due_ms` 同一条：`plant_time + 配置生长`（都是绝对值）。
    缺 `plant_time`（我们没回写过）才退回 `left_time > 0`。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    item_id = num(row.get("plant_item_id"))
    if item_id is None or item_id < 0:
        return False
    start = num(row.get("plant_time"))
    seconds = num(pl.crop_config(item_id).get("time_produce"))
    if start is not None and int(start) > 0 and seconds:
        return int(start) + int(seconds) * 1000 > now
    left = num(row.get("left_time"))
    return left is not None and left > 0


def pending(store, *, factories: list | None = None, fields: list | None = None) -> dict[int, int]:
    """**正在生产量**（还没入库）→ `{item_id: 份数}`：工厂队列里未完工的 + 地里还没成熟的。

    ⚠ 与 `现有量` 严格分开（三量口径见 `quantity.py`）：

    * 返的是**份数**不是锅数/块数 —— 工厂一锅 `quantity` 份（饲料 3 份），一块地 `quantity` 份；
    * 估算与排产都要减掉它，否则会「同一份产出算两遍」（排了 20 件，下一轮又排 20 件）；
    * 它**不能**拿去交单/喂动物 —— 那些只能用 `stock()`（现有量）。
    """
    out: dict[int, int] = {}
    for factory in factories if factories is not None else factory_list(store):
        for product in getattr(factory, "growing", None) or []:
            item_id = num(product.get("item_id"))
            if item_id is None:
                continue
            out[int(item_id)] = out.get(int(item_id), 0) + product_quantity(item_id)
    if store is not None:
        now = int(time.time() * 1000)
        for row in store.table_rows("farm_field"):
            item_id = num(row.get("plant_item_id"))
            if item_id is None or item_id < 0:
                continue
            if not field_still_growing(row, now_ms=now):
                continue                     # 空地 / 已成熟（已成熟算「马上就有」，不重复压需求）
            out[int(item_id)] = out.get(int(item_id), 0) + int(pl.crop_config(item_id).get("quantity") or 1)
    return out


def quantify(item_id: object, need: int = 0, *, store=None,
             factories: list | None = None) -> "qm.Quantity":
    """一件物品的三量（现有 / 待收 / 在产 / 需求）—— 直接转给 `quantity.measure`。

    仓库页、订单页要解释「为什么不再排产 / 为什么还不能交」时用它，别再各自拿 `stock()` 猜。
    """
    rows = factories if factories is not None else factory_list(store)
    return qm.measure(item_id, need, store=store, factories=rows)


# ---------------------------------------------------------------------------
# 四、产能估算：这单要等多久（用于「超过 n 小时就删」）
# ---------------------------------------------------------------------------

def product_quantity(item_id: object) -> int:
    """一锅产几个（配置表 `quantity`）；作物是「一块地收几个」。"""
    entry = catalog.get_catalog().entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    return max(1, num(raw.get("quantity")) or 1)


def product_time_ms(item_id: object) -> int | None:
    """一锅/一季要多久（配置表 `time_produce` 秒 → 毫秒）。"""
    entry = catalog.get_catalog().entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    seconds = num(raw.get("time_produce"))
    return seconds * 1000 if seconds else None


def recipe(item_id: object) -> list[dict]:
    """工厂产物配方 → `[{id, count}]`；作物/无配方返回空。"""
    return list(fl.product_config(item_id).get("material") or [])


def produced_by(item_id: object) -> list[int]:
    """哪些工厂建筑能产这件物品（配置表 `produced_by` 的 building_id）。"""
    entry = catalog.get_catalog().entry(item_id) or {}
    out = [int(p["building_id"]) for p in entry.get("produced_by") or []
           if num(p.get("building_id")) is not None]
    if out:
        return out
    for factory_id in (catalog.get_catalog().buildings or {}):
        if int(item_id) in fl.factory_products(factory_id):
            out.append(int(factory_id))
    return out


def estimate_ms(item_id: int, qty: int, *, stock_now: dict[int, int],
                policies_map: dict[int, Policy], factories: list, fields: list[int],
                depth: int = 0, field_total: int | None = None,
                unknown: list[str] | None = None) -> int | None:
    """估算「再生产 qty 个这件物品」要多久（毫秒）；本地完全判不了才返回 None。

    口径刻意**偏保守**（宁可多算时间，也别把该删的单留下）：

    * 作物：`ceil(qty / (每块产量 × 地块数)) × 生长时间`；地块数优先取**总地块数**
      （`field_total`）—— 地全种满了也该算得出「这茬收完再种」的时间，不能一句「估不出」；
    * 工厂货：`ceil(qty / (每锅产量 × 槽位数)) × 生产时间`；槽位优先取**空闲**槽位，
      全满则按整线产能 + 在产最慢那一锅的剩余（排队）估；
    * **本地没有对应产线**时按「单槽位」估（最慢情况）—— 这条原先直接返回 None，
      于是「猪肉（4 小时/份）本地没肉联厂」的订单一条都删不掉，正是
      「剩余生产时间 > n 小时不生效」的主因之一；
    * 原料不够 → 递归估原料生产时间，**不再看「自动生产开关」**（估时是事实判断，
      开关只决定「要不要真去排产」）；原料估不出时保留本体时间，并写进 `unknown`；
    * 建造中的工厂不算产能（往它排产服务端回 20083「建造还未完成」）；
    * 只有「这类物品本地根本不产」（category 不是 1/2）才返回 None。
    """
    if qty <= 0:
        return 0
    category = category_of(item_id)
    if category == 1:
        per = max(1, product_quantity(item_id))
        grow = product_time_ms(item_id)
        if grow is None:
            return None
        if is_tree_product(item_id):
            # 果树 / 花丛产物：产能在**果园里的树**上，与农田地块数无关 ——
            # 拿「地块数」估会在「农田没空地」时返回 None，订单被当成「本地不产」删掉。
            # 这里按「至少 1 棵树」保守估（宁可多算时间，也别误删该留的单）。
            capacity = 1
        else:
            capacity = max(int(field_total or 0), len(fields))
        if capacity <= 0:
            return None
        waves = math.ceil(qty / (per * capacity))
        return waves * grow
    if category != 2:
        return None
    per = max(1, product_quantity(item_id))
    grow = product_time_ms(item_id)
    if grow is None:
        return None
    lines = [f for f in factories
             if not getattr(f, "building", False)
             and item_id in fl.factory_products(getattr(f, "item_id", 0))]
    if lines:
        capacity = sum(max(1, int(getattr(f, "capacity", 0) or 0)) for f in lines)
        free = sum(max(0, int(getattr(f, "free_slots", 0) or 0)) for f in lines)
    else:
        capacity, free = 1, 0          # 没这条线：按单槽位估（最慢），不当作「估不出」
    slots = free if free > 0 else capacity
    runs = math.ceil(qty / (per * slots))
    base = runs * grow
    if lines and free <= 0:
        # 槽位全满：先等现在这批出炉（取在产里最慢那一锅；字段缺失就按一锅时长兜底）
        wait = 0
        for factory in lines:
            for product in getattr(factory, "products", []) or []:
                left = fl.product_left_ms(product)
                if left is not None and int(left) > wait:
                    wait = int(left)
        base += wait or grow
    mats = recipe(item_id)
    if not mats or depth >= 2:
        return base
    worst_material = 0
    for material in mats:
        need = runs * slots * int(material.get("count") or 1)
        have = int(stock_now.get(int(material["id"]), 0))
        missing = need - have
        if missing <= 0:
            continue
        guess = estimate_ms(int(material["id"]), missing, stock_now=stock_now,
                            policies_map=policies_map, factories=factories, fields=fields,
                            depth=depth + 1, field_total=field_total, unknown=unknown)
        if guess is None:
            # 原料估不出（比如要养殖产物）→ 别把本体时间也丢掉：本体已经够久就该删
            if unknown is not None:
                unknown.append(name_of(int(material["id"])))
            continue
        worst_material = max(worst_material, guess)
    return base + worst_material


def _demand_of(order: object) -> dict[int, int]:
    """订单需求 → `{item_id: count}`（既吃 `Order` 也吃 dict）。"""
    if hasattr(order, "demand"):
        return {int(k): int(v) for k, v in order.demand().items()}
    items = (order or {}).get("items") if isinstance(order, dict) else None
    out: dict[int, int] = {}
    for item in items or []:
        item_id = num(item.get("item_id"))
        if item_id is not None:
            out[item_id] = out.get(item_id, 0) + int(num(item.get("count")) or 0)
    return out


def order_id_of(order: object) -> int | None:
    return num(getattr(order, "order_id", None) or (order or {}).get("order_id")
               if isinstance(order, dict) else getattr(order, "order_id", None))


def judge_order(order: object, *, stock_now: dict[int, int],
                policies_map: dict[int, Policy], factories: list, fields: list[int],
                rules_map: dict, now_ms: int | None = None,
                pending_now: dict[int, int] | None = None,
                field_total: int | None = None) -> dict:
    """这单该不该自动删 → `{"delete": bool, "reasons": [...], "hours": float|None, "demand": {}}`。

    三条规则按顺序判（命中一条就删，理由全列出来方便回看）：

    1. 需求里有**黑名单**物品；
    2. 需求里某件物品**库存为 0 且没开自动生产**；
    3. 预计生产完成时间 **> n 小时**。

    ⚠ 三量口径（`quantity.py`）：规则 2 的「库存为 0」必须是
    `现有 + 正在生产 == 0`，规则 3 的待生产量也先扣在产 ——
    不然「20 件正在生产、库存 0」会被误判成缺货并把单删掉。

    ⚠ 规则 3 的「估算」不再看**自动生产开关**（2026-10-19 修）：开关只决定
    「要不要真去排产」，而「这单还要做多久」是事实判断。以前没开自动生产的物品
    直接跳过 → `hours=None` → 永远不删，用户看到的就是「超过 n 小时不生效」。
    现在每件缺口都估（作物按**总地块数**、工厂货按**整线产能 + 排队**，
    本地没产线则按单槽位算最慢），只有「本地根本不产这类东西」才算估不出。
    """
    demand = _demand_of(order)
    inflight_map = pending_now or {}
    reasons: list[str] = []
    blacklist = set(int(x) for x in (rules_map or {}).get("blacklist") or [])
    hit = sorted(item for item in demand if item in blacklist)
    if hit:
        reasons.append("名单：" + "、".join(name_of(item) for item in hit))
    if (rules_map or {}).get("delete_zero", True):
        zero = sorted(item for item in demand
                      if int(stock_now.get(item, 0)) + int(inflight_map.get(item, 0)) <= 0
                      and not (policies_map.get(item) and policies_map[item].auto_produce))
        if zero:
            reasons.append("零库存且不自动生产：" + "、".join(name_of(item) for item in zero))
    hours = None
    worst = 0
    unknown: list[str] = []
    material_unknown: list[str] = []
    for item_id, need in sorted(demand.items()):
        have = int(stock_now.get(item_id, 0))
        inflight = int(inflight_map.get(item_id, 0))
        missing = int(need) - have - inflight
        if missing <= 0:
            continue                       # 现有 + 在产 已经够这单了
        guess = estimate_ms(item_id, missing, stock_now=stock_now,
                            policies_map=policies_map, factories=factories, fields=fields,
                            field_total=field_total, unknown=material_unknown)
        if guess is None:
            unknown.append(name_of(item_id))
            continue
        worst = max(worst, guess)
    if worst:
        hours = worst / 3_600_000
        limit = float((rules_map or {}).get("max_hours") or DEFAULT_MAX_HOURS)
        if hours > limit:
            reasons.append(f"预计 {hours:.1f} 小时 > 上限 {limit:g} 小时")
    if unknown:
        reasons.append("估不出耗时（本地不产这类东西）：" + "、".join(unknown))
    if material_unknown and not reasons:
        reasons.append("原料估不出（要养殖/外购）：" + "、".join(sorted(set(material_unknown))))
    delete = bool(hit) or any(r.startswith(("零库存", "预计")) for r in reasons)
    return {"delete": delete, "reasons": reasons, "hours": hours, "demand": demand}


# ---------------------------------------------------------------------------
# 五、生产计划（不发包）
# ---------------------------------------------------------------------------

@dataclass
class Task:
    """一个待执行的生产任务：`produce` = 给某座工厂排几锅，`plant` = 种几块地。"""

    kind: str                        # "produce" | "plant"
    item_id: int
    runs: int = 1
    factory_id: int | None = None
    field_ids: tuple[int, ...] = ()
    expect_ms: int | None = None
    note: str = ""

    @property
    def name(self) -> str:
        return name_of(self.item_id)

    def describe(self) -> str:
        if self.kind == "produce":
            return (f"排产 {self.name} ×{self.runs} 锅（工厂 {self.factory_id}，"
                    f"每锅约 {_human(self.expect_ms)}）")
        return (f"补种 {self.name} ×{len(self.field_ids)} 块"
                f"（约 {_human(self.expect_ms)}，地块 {', '.join(map(str, self.field_ids[:6]))}"
                f"{' …' if len(self.field_ids) > 6 else ''}）")


def _human(ms: object) -> str:
    value = num(ms)
    if value is None:
        return "—"
    if value <= 0:
        return "已好"
    minutes = value / 60000
    if minutes < 60:
        return f"{minutes:.0f} 分"
    return f"{minutes / 60:.1f} 小时"


@dataclass
class _PlanCtx:
    stock_now: dict[int, int]
    policies_map: dict[int, Policy]
    factories: list
    fields: list[dict]
    wallet: int | None
    tasks: list[Task] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    used_fields: set[int] = field(default_factory=set)
    slots_used: dict[int, int] = field(default_factory=dict)
    planned_gold: int = 0
    max_tasks: int = DEFAULT_MAX_TASKS
    max_fields: int = DEFAULT_MAX_FIELDS
    #: 正在生产量（份）—— 排产前先扣掉，否则「厂里已排 20 件」下一轮还会再排 20 件
    pending_now: dict[int, int] = field(default_factory=dict)
    #: 「能生产就生产」模式用：原料不够时**别逐件刷 note**（调用方会自己汇总成一条）
    quiet_materials: bool = False
    #: 玩家等级：补种前要判 `level_unlock`，不然服务端回 20086「无法操作未解锁事物」
    level: int | None = None
    #: 现在的快照还能不能用来判断地块（旧了就一条都不种，只排工厂）
    allow_plant: bool = True
    #: 已经提示过「这是养殖产物」的物品 —— 同一个订单板上有 6 单要牛奶时，
    #: 之前会连着刷 6 行一模一样的提示（2026-10-18 实测），看着像复读机。
    noted_animals: set[int] = field(default_factory=set)

    @property
    def room(self) -> int:
        return max(0, self.max_tasks - len(self.tasks))


#: 物品「来源」五类。补货/订单都要按来源分流，**不能一律当工厂货**：
#: 作物归种植（种地收），蛋/奶/肉/毛归养殖（动物产出，只能去动物栏收），
#: 配方成品归工厂（排产）。用户 2026-10-18 的原话：
#: 「鸡蛋，牛奶等补货是在养殖部分，注意区分来源，农作物是种植」。
SOURCE_CROP = "crop"
SOURCE_ANIMAL = "animal"
SOURCE_FACTORY = "factory"
#: 果树 / 花丛产物（苹果 205001 … 芒果 205008）：**进谷仓（category=1）但产地是
#: 果园花圃**，走 `fruit/harvest`，不是农田地块 —— 2026-10-31 用户指出界面把它们
#: 报成「农田通道收」。配置表里果树段指向的产物就是这一族。
SOURCE_TREE = "tree"
SOURCE_OTHER = "other"
SOURCE_LABELS = {SOURCE_CROP: "种植", SOURCE_ANIMAL: "养殖",
                 SOURCE_FACTORY: "工厂", SOURCE_TREE: "果园",
                 SOURCE_OTHER: "未知"}
#: 来源 → 归属哪条通道（写进提示里，用户一眼知道「该等谁」）
SOURCE_LANE = {SOURCE_CROP: "农田通道", SOURCE_ANIMAL: "养殖通道",
               SOURCE_FACTORY: "工厂排产", SOURCE_TREE: "果园通道",
               SOURCE_OTHER: "—"}


def _graph_hint(item_id: int, stock: dict | None = None, demand: int = 0) -> str:
    """物品谱系的一句话「缺了怎么补」；失败回空串。

    **绝不让分析拖垮排产**：`item_graph` 读的是配置表，理论上不会失败；
    但它是「解释层」，解释不出来最多少一句提示，不能因此一条任务都不排。
    """
    try:
        import item_graph

        return item_graph.short_hint(int(item_id), stock=stock or {},
                                     demand={int(item_id): int(demand)} if demand else None)
    except Exception:  # noqa: BLE001
        return ""


@functools.lru_cache(maxsize=8192)
def _tree_owner_cached(cat_id: int, item_id: int) -> str:
    """产出它的果树 / 花丛 / 蜂箱名 —— 果园花圃通道；不是就空串。

    判据取 `item_graph` 的产线（配置表 tree / bush / hive 段指向的那个产物）：
    苹果 205001 … 芒果 205008 的 `category` 同样是 1（进谷仓），但它们产在**果树**上、
    走 `fruit/harvest`，**不是**农田地块；蜂糖 211001 同理产在**蜂箱**
    （`beehive/harvest`）。以前按 category 一刀切，界面就报成「农田通道收」，
    补货还会拿它们去排种地（2026-10-31 用户指出）。

    `cat_id` 只作缓存键（配置表换了就失效），与 `_maker_building_cached` 同一写法。
    """
    try:
        import item_graph

        for one in item_graph.producers(int(item_id)):
            if getattr(one, "kind", "") in ("tree", "bush", "hive"):
                return getattr(one, "name", "") or ""
    except Exception:          # noqa: BLE001 —— 解释层失败不许拖垮排产
        return ""
    return ""


def tree_owner(item_id: object) -> str:
    """`(果树 / 花丛名)`；**不是果园产物**回空串。对外可用的那一层。"""
    iid = num(item_id)
    if iid is None:
        return ""
    return _tree_owner_cached(id(catalog.get_catalog()), int(iid))


def is_tree_product(item_id: object) -> bool:
    """这件东西是不是果园花圃产的吗（苹果 / 玫瑰 / 蜜桃 … / 蜂糖）。"""
    return bool(tree_owner(item_id))


@functools.lru_cache(maxsize=8192)
def _item_source_cached(cat_id: int, item_id: int) -> tuple[str, str]:
    """`item_source` 的缓存体（配置静态、判定纯函数）。

    `warehouse_rows` 每行都要问来源（194 行 × 多轮），而 `_maker_building` 要遍历
    全部建筑 → 一次 build_pages 光这条路就 7000+ 次、37 万次 `factory_products`。

    ⚠ 判序：**先看是不是果树产物，再看 category==1**。反过来的话苹果（category=1）
    会被一口咬定成「种植」，补货甚至去排种地。
    """
    tree = _tree_owner_cached(cat_id, item_id)
    if tree:
        return SOURCE_TREE, tree
    if category_of(item_id) == 1:
        return SOURCE_CROP, ""
    building = _maker_building(item_id)
    if building[0]:
        return SOURCE_FACTORY, building[1]
    owner = _animal_owner(item_id)
    if owner:
        return SOURCE_ANIMAL, owner
    return SOURCE_OTHER, ""


def item_source(item_id: object) -> tuple[str, str]:
    """这件东西**从哪来** → `(来源码, 产出者或建筑名)`，例如 `("animal", "奶牛")`。

    判定顺序与 `_plan_item` 的分派**必须一致**，否则「算得出缺口却排不了」会在两边打架：

    1. 谷仓品类（`category=1`）→ 种植（没有「生产者」，detail 为空串）；
    2. 有工厂配方（`fl.factory_products` 命中）→ 工厂，detail = 建筑名；
    3. 配置里带 `animal_id` → 养殖，detail = 动物名（`animal_id` 就是产出它的物种）；
    4. 都不沾 → 未知（配置表里没有可生产的配方）。

    detail 只放**产出者/建筑名**，不带括号也不带「养殖」前缀 ——
    拼句子时才有得选：`牛奶×3（奶牛 产出）` / 单行标签 `养殖（奶牛 产出）`。
    """
    iid = num(item_id)
    if iid is None:
        return SOURCE_OTHER, ""
    return _item_source_cached(id(catalog.get_catalog()), int(iid))


def source_label(item_id: object) -> str:
    """界面上用的短标签：`养殖（奶牛 产出）` / `种植` / `工厂（糕点铺）` / `未知`。"""
    source, detail = item_source(item_id)
    if source == SOURCE_ANIMAL and detail:
        return f"{SOURCE_LABELS[source]}（{detail} 产出）"
    if source == SOURCE_FACTORY and detail:
        return f"{SOURCE_LABELS[source]}（{detail}）"
    if source == SOURCE_TREE and detail:
        return f"{SOURCE_LABELS[source]}（{detail} 产出）"
    return SOURCE_LABELS.get(source, SOURCE_LABELS[SOURCE_OTHER])


def _animal_owner(item_id: int) -> str:
    """这件东西是不是**养殖产物**？是就返回产出它的动物名，否则空串。

    2026-10-18 修：牛奶 202002 / 鸡蛋 202001 / 猪肉 202003 之前被当成「工厂货」，
    走到 `_plan_goods` 找不到工厂 → 只记一句「没有能生产的工厂（配方建筑未建）」，
    看起来像配置缺了，实际上是**该去动物栏收**。判据取自配置表：产物条目的 `animal_id`
    就是产出它的动物物种。
    """
    entry = catalog.get_catalog().entry(item_id) or {}
    raw = entry.get("raw_config") or {}
    owner = num(raw.get("animal_id"))
    if owner is None:
        return ""
    return catalog.get_catalog().name(owner) or str(int(owner))


@functools.lru_cache(maxsize=8192)
def _maker_building_cached(cat_id: int, item_id: int) -> tuple[int, str]:
    """`_maker_building` 的缓存体：遍历全部建筑 × 配方，每次约 0.2ms，但会被调上万次。"""
    cat = catalog.get_catalog()
    for building_id in sorted(getattr(cat, "buildings", {}) or {}):
        try:
            if item_id in fl.factory_products(building_id):
                return int(building_id), (cat.name(building_id) or str(building_id))
        except (TypeError, ValueError):
            continue
    return 0, ""


def _maker_building(item_id: int) -> tuple[int, str]:
    """谁能产这件东西 → `(建筑 id, 名称)`；没有就 `(0, "")`。

    用来把「没有能生产的工厂」说清楚到底是**没建那座厂**，还是配置里压根没有配方。
    """
    return _maker_building_cached(id(catalog.get_catalog()), int(item_id))


def maker_building(item_id: object) -> tuple[int, str]:
    """对外可用的那一层：`(产出它的建筑 id, 厂名)`；不是工厂品就 `(0, "")`。

    2026-10-31 用户口径：「货仓 逐项库存监控 · 工厂产品（货仓）+ 其它（125 行）
    这部分的产品按照工厂来源排序，现在太乱了」—— 逐项监控的行序改用这个建筑 id
    当一级键，同一座厂的产物聚在一起、厂与厂之间按建筑 id 升序（105003 糕点铺 →
    105032 冰沙甜品店）。

    ⚠ 这个 id 取自**配置表**（`fl.factory_products`），不随库存 / 开关 / 等级变化 ——
    逐项监控的行序必须「与数据无关」，否则一开一关就整块重建（见 `monitor_rows`）。
    """
    iid = num(item_id)
    if iid is None:
        return 0, ""
    return _maker_building_cached(id(catalog.get_catalog()), int(iid))


def _plan_goods(ctx: _PlanCtx, item_id: int, need: int, *, depth: int = 0) -> int:
    """给工厂货排产 → 已安排的产量（件）。原料按「先扣库存」记账，不够就少排几锅。"""
    per_run = product_quantity(item_id)
    grow = product_time_ms(item_id)
    runs_needed = math.ceil(need / per_run)
    candidates = [f for f in ctx.factories
                  if item_id in fl.factory_products(getattr(f, "item_id", 0))]
    if not candidates:
        source, detail = item_source(item_id)
        if source == SOURCE_ANIMAL:
            # 只提示一次：同一种养殖产物被多张订单同时要，不要一行一遍
            if int(item_id) not in ctx.noted_animals:
                ctx.noted_animals.add(int(item_id))
                hint = _graph_hint(int(item_id), ctx.stock_now)
                ctx.notes.append(f"{name_of(item_id)} 是养殖产物（{detail}）—— "
                                 "归养殖通道：动物到点收一次才进仓库"
                                 + (f"；{hint}" if hint else ""))
            return 0
        need_building, building_name = _maker_building(item_id)
        if need_building:
            ctx.notes.append(f"{name_of(item_id)} 需要「{building_name}」"
                             f"（{need_building}）—— 还没建，这一单做不出来")
        else:
            ctx.notes.append(f"{name_of(item_id)} 配置表里没有可生产的配方")
        return 0
    mats = recipe(item_id)
    planned = 0
    for factory in sorted(candidates, key=lambda f: -getattr(f, "free_slots", 0)):
        free = getattr(factory, "free_slots", 0) - ctx.slots_used.get(factory.id, 0)
        if free <= 0 or runs_needed <= 0 or ctx.room <= 0:
            continue
        limit = min(runs_needed, free)
        for material in mats:
            count = int(material.get("count") or 1)
            available = int(ctx.stock_now.get(int(material["id"]), 0))
            limit = min(limit, available // count if count else limit)
        if limit <= 0:
            continue
        for material in mats:
            count = int(material.get("count") or 1)
            ctx.stock_now[int(material["id"])] = \
                int(ctx.stock_now.get(int(material["id"]), 0)) - limit * count
        ctx.slots_used[factory.id] = ctx.slots_used.get(factory.id, 0) + limit
        ctx.tasks.append(Task(kind="produce", item_id=item_id, runs=limit,
                              factory_id=int(factory.id), expect_ms=grow,
                              note=f"{factory.name} #{factory.id}"))
        planned += limit * per_run
        runs_needed -= limit
    # 原料不够 → 只补一层（作物的自动生产看它自己的策略开关）
    if runs_needed > 0:
        short = []
        for material in mats:
            count = int(material.get("count") or 1)
            need_material = runs_needed * count
            have = int(ctx.stock_now.get(int(material["id"]), 0))
            if need_material > have:
                short.append((int(material["id"]), need_material - have))
        for material_id, missing in short:
            policy = ctx.policies_map.get(material_id)
            if depth >= 1:
                if not ctx.quiet_materials:
                    ctx.notes.append(f"{name_of(item_id)} 原料不够：缺 {name_of(material_id)}×{missing}")
                continue
            if policy is not None and not policy.auto_produce:
                # 只有用户**显式关掉**这件原料的自动生产时才不补（2026-11-19 同口径：
                # 以前 `policy is None` 也拦，「生菜没设过策略 → 蔬菜面永远做不出来」）。
                ctx.notes.append(f"{name_of(item_id)} 原料不够：缺 {name_of(material_id)}×{missing}"
                                 "（该原料的自动生产被关掉了）")
                continue
            made = _plan_item(ctx, material_id, missing, depth=depth + 1)
            if made:
                ctx.notes.append(f"同时补原料 {name_of(material_id)}×{made}（给 "
                                 f"{name_of(item_id)} 用）")
    return planned


def _plan_crops(ctx: _PlanCtx, item_id: int, need: int) -> int:
    """给作物安排补种 → 已安排的地块数（不算产量）。"""
    # 等级不够的作物种下去服务端会拒（实测 20086「无法操作未解锁事物」）——
    # 本地配置表照样列出它、照样算得出「缺这块」，所以必须在这里拦。
    if not ctx.allow_plant:
        return 0                      # 快照太旧：地块信息不可信，这一轮不种（20006 的本地防线）
    unlock = num(pl.crop_config(item_id).get("level_unlock"))
    if ctx.level is not None and unlock is not None and int(unlock) > int(ctx.level):
        ctx.notes.append(f"{name_of(item_id)} 需要 Lv{unlock}（当前 Lv{ctx.level}）—— 种不了")
        return 0
    per = product_quantity(item_id)
    grow = product_time_ms(item_id)
    need_fields = math.ceil(need / per)
    rows = [row for row in ctx.fields if int(row.get("id") or 0) not in ctx.used_fields]
    take = min(need_fields, len(rows), ctx.max_fields - len(ctx.used_fields),
               max(0, ctx.room) * 12)          # 一个任务 = 一条请求 ≤12 块
    cost_each = int(pl.crop_config(item_id).get("plant_cost") or 0)
    if cost_each and ctx.wallet is not None:
        affordable = max(0, (int(ctx.wallet) - ctx.planned_gold) // cost_each)
        if take > affordable:
            ctx.notes.append(f"金币只够再种 {affordable} 块 {name_of(item_id)}"
                             f"（要种 {take} 块）")
            take = affordable
    if take <= 0:
        ctx.notes.append(f"{name_of(item_id)} 没有可用空地（或金币不够）")
        return 0
    chosen = rows[:take]
    ctx.used_fields.update(int(row["id"]) for row in chosen)
    ctx.planned_gold += cost_each * take
    ctx.tasks.append(Task(kind="plant", item_id=item_id, runs=take,
                          field_ids=tuple(int(row["id"]) for row in chosen),
                          expect_ms=grow, note=f"种 {take} 块"))
    return take


def _plan_item(ctx: _PlanCtx, item_id: int, need: int, *, depth: int = 0) -> int:
    """按品类分派：作物去种地、工厂货去排产。

    ⚠ `need` 是**需求量**；进来先扣**正在生产量**（`ctx.pending_now`），只有净缺口才排产。
    不扣的话：「现有 0、下限 20、工厂已排 20 件」→ 下一轮又排 20 件，原料白烧。
    """
    if need <= 0 or ctx.room <= 0:
        return 0
    inflight = int(ctx.pending_now.get(int(item_id), 0) or 0)
    need = int(need) - inflight
    if need <= 0:
        if inflight:
            ctx.notes.append(f"{name_of(item_id)} 还差的部分已由在产 {inflight} 件覆盖 —— 不再排产")
        return 0
    category = category_of(item_id)
    if category == 1 and is_tree_product(item_id):
        # 果树 / 花丛产物：**不能种地**（`crops/plant` 只认地块作物）——
        # 以前按 category==1 一刀切会排成「种苹果到地里」，服务端必拒。
        # 缺口由「按来源分流」那段统一说明（归果园通道）。
        return 0
    if category == 1:
        made = _plan_crops(ctx, item_id, need) * product_quantity(item_id)
    elif category == 2:
        made = _plan_goods(ctx, item_id, need, depth=depth)
    else:
        made = 0
    if made:
        # 本轮排出去的也算「在产」：同一件物品被两次要货时不会重复排
        ctx.pending_now[int(item_id)] = inflight + made
    return made


def _merge_tasks(tasks: list[Task]) -> None:
    """就地合并「同一件东西的多条任务」—— 兜底，别让同一块地被排两次。

    为什么需要：`plan_production` 有两条入口（订单缺货 / 低于下限），而原料会被
    「给别的产品补原料」再排一遍。上面已经用 `ctx.pending_now` 记账保证只排一次，
    但两条路径的思路不同、以后改一处忘一处就会复发。真发出去的样子是：
    两个 `crops/plant` 带**完全相同的地块 id**，第一条 `result=1`、第二条 20006 ——
    白白多发一条请求，日志里看着像「重复扣钱」（2026-10-17 实测）。
    """
    merged: dict[tuple, Task] = {}
    order: list[tuple] = []
    for task in tasks:
        key = (task.kind, task.item_id, getattr(task, "factory_id", None))
        if key not in merged:
            merged[key] = task
            order.append(key)
            continue
        keep = merged[key]
        keep.runs = int(keep.runs or 0) + int(task.runs or 0)
        ids = list(keep.field_ids or ())
        for fid in list(task.field_ids or ()):
            if fid not in ids:
                ids.append(fid)
        keep.field_ids = tuple(ids)
    tasks[:] = [merged[key] for key in order]


def plan_production(store, *, demand: dict[int, int] | None = None,
                    policies_map: dict[int, Policy] | None = None,
                    max_tasks: int = DEFAULT_MAX_TASKS,
                    factories: list | None = None,
                    fields: list[dict] | None = None,
                    allow_plant: bool | None = None,
                    demand_cap: str = DEMAND_CAP_POLICY) -> tuple[list[Task], list[str]]:
    """算出这一轮该生产什么 → `(任务列表, 说明)`。

    两种触发方式（可同时给）：

    * `demand={item_id: 缺多少}`：订单 / 火车车厢缺货
      （**没设过策略行的物品照样补**，只有显式关掉 `auto_produce` 才跳过 ——
      2026-11-19 改：以前要求必须有策略行，缺货就永远补不上）；
    * 没给 demand 或额外补货：策略里 `auto_produce` 且库存 < 下限的物品，补到上限。

    `demand_cap` 决定 demand 分支里「这一轮最多为它排多少」用谁封顶：

    * `DEMAND_CAP_POLICY`（默认，订单用）：**2026-11-19 起也直接用缺口**
      （以前是 `min(缺口, max_count)`，导致「上限 13、订单缺 15」永远差 2 件）；
    * `DEMAND_CAP_DEMAND`（火车用）：`缺口` 本身，**不看 max_count** ——
      单节车厢可能一次要 6 件、而上限只填了 2，按上限排就永远装不满，
      火车会卡在同一节车厢上。这时「上限」临时让位给车厢需求。

    计划本身不发包；同一份库存会被逐条扣减，所以不会把一份原料排两次。
    """
    if demand_cap not in DEMAND_CAPS:
        # 拼错就炸，别静默退化成 `policy` —— 火车会卡在装不满的车厢上，很难查
        raise ValueError(f"demand_cap 只能是 {DEMAND_CAPS}，收到 {demand_cap!r}")
    facts = policies_map if policies_map is not None else policies(store)
    stock_now = stock(store)
    factory_rows = factories if factories is not None else factory_list(store)
    field_rows = fields if fields is not None else free_fields(store)
    # 三量里的「正在生产量」：排产前必须先扣掉（现有 + 在产 ≥ 目标就别再排）
    pending_now = pending(store, factories=factory_rows)
    ctx = _PlanCtx(stock_now=dict(stock_now), policies_map=facts, factories=factory_rows,
                   fields=field_rows, wallet=pl.wallet_of(store) if store is not None else None,
                   max_tasks=max(1, int(max_tasks)), pending_now=dict(pending_now),
                   level=pl.level_of(store) if store is not None else None,
                   allow_plant=(plant_allowed(store) if allow_plant is None
                                else bool(allow_plant)))

    # 1) 订单缺货（先满足订单，再谈补货）
    #: 排不出去的缺口（需求 − 现有 − 在产 − 本轮安排）—— 用来在结尾说清「还差什么」，
    #: 而不是永远只写一句「这一轮没有需要生产的东西」。
    unplanned: dict[int, int] = {}
    for item_id, need in sorted((demand or {}).items(), key=lambda kv: -kv[1]):
        policy = facts.get(int(item_id))
        # 2026-11-19 改：**不再要求「这件货有策略行」**。以前 `policy is None` 直接跳过，
        # 于是「订单缺玫瑰蜡烛，但没给它设过上下限」就永远补不上（真库实测 9 个缺口里
        # 有 1 个是这种）。只有用户**显式关掉**这件货的自动生产时才不补。
        if policy is not None and not policy.auto_produce:
            continue
        if int(item_id) in FISHERY_ITEM_IDS:
            continue          # 鱼饵/海鲜归「鱼饵垂钓」页，见 FISHERY_ITEM_IDS
        have = int(ctx.stock_now.get(int(item_id), 0))
        # ⚠ 用 `ctx.pending_now`（**本轮已排进去的账**），不是排产前那份 `pending_now`：
        # 同一件东西可能先被「给别的产品补原料」排过一轮，再用旧账算就会重复排。
        inflight = int(ctx.pending_now.get(int(item_id), 0))
        missing = int(need) - have - inflight          # 需求 − 现有 − 在产
        who = "车厢" if demand_cap == DEMAND_CAP_DEMAND else "订单"
        if missing <= 0:
            if inflight:
                # ⚠ 别写 `need - have`：库存补上来之后它会是负数，界面上看着像算错了
                ctx.notes.append(f"{name_of(item_id)}：{who}还要 "
                                 f"{max(0, int(need) - have)} 件，在产 {inflight} 件够补 "
                                 "—— 不再排产")
            continue
        gross = int(need) - have
        if demand_cap == DEMAND_CAP_DEMAND:
            # 火车：这一节车厢要多少就排多少，**不看用户设的物品上限**
            # （上限只是日常囤货的天花板；车厢需求是「一次就要这么多」，按上限封顶
            #   会让这节永远装不满，整列车卡住）
            cap = gross
        else:
            # 订单：上限是「别囤太多」的天花板，但**订单要多少就得有多少** ——
            # 以前 `min(缺口, 上限)` 会把「上限 13、订单缺 15」永远卡在 2 件缺口上。
            # 现在按缺口排（上限只当建议，不再截断订单需求）。
            cap = gross
        # 传给 `_plan_item` 的是「现有之外的毛需求」—— 在产由它内部统一扣（只扣一次）
        made = _plan_item(ctx, int(item_id), min(gross, cap))
        if made:
            ctx.notes.append(f"{who}缺 {name_of(item_id)}×{int(need) - have}"
                             f"（现有 {have}、在产 {inflight}）→ 已安排 {made}")
        if missing - made > 0:
            unplanned[int(item_id)] = missing - made

    # 2) 低于下限 → 补到上限（下限也按「现有 + 在产」比，不然永远补不完）
    for policy in sorted(facts.values(), key=lambda p: p.item_id):
        # ⚠ 这里曾经写成 `max_count <= min_count` → 「上限 = 下限」（最常见的设完法：
        # 「这件我就要 N 个，多了卖、少了补」）会被整条跳过，于是逐物品开关打开了也
        # 永远不补货 —— 用户看到的就是「自动生产完全是无效的状态」。
        # 只有「上限 < 下限」（自相矛盾）才跳过；上限 = 下限时补到下限即可。
        if not policy.auto_produce or policy.max_count < policy.min_count:
            continue
        if int(policy.item_id) in FISHERY_ITEM_IDS:
            continue          # 同上：垂钓/诱饵排产由 farm_fishery 负责，这里不重复排
        have = int(ctx.stock_now.get(policy.item_id, 0))
        # 同上：必须算上**本轮刚为它排的**（原料补货那条分支可能已经排过红糖）
        inflight = int(ctx.pending_now.get(policy.item_id, 0))
        if have + inflight >= policy.min_count:
            continue
        target = policy.max_count - have - inflight
        made = _plan_item(ctx, policy.item_id, target)
        if made:
            ctx.notes.append(f"{policy.name} 库存 {have}"
                             f"{f' + 在产 {inflight}' if inflight else ''} < 下限 {policy.min_count}"
                             f" → 补到 {policy.max_count}（安排 {made}）")
        if target - made > 0:
            unplanned[int(policy.item_id)] = max(
                unplanned.get(int(policy.item_id), 0), target - made)

    _merge_tasks(ctx.tasks)

    if not ctx.tasks:
        if unplanned:
            # 别只说「没有需要生产的东西」：订单明明缺着奶油/牛奶时这句话就是误导
            # （2026-10-18 用户原话：「订单缺失的物品没有自动生产」）。
            # 卡在哪由上面的逐条 notes 说明（在产够补 / 养殖等收 / 缺建筑 / 没空地）。
            detail = "、".join(f"{name_of(iid)}×{n}"
                               for iid, n in sorted(unplanned.items(), key=lambda kv: -kv[1]))
            ctx.notes.append(f"这一轮没排出任务：还缺 {detail} —— "
                             "原因见上面（在产够补 / 养殖等收 / 缺建筑 / 没空地）")
            # 把「还缺」落到「怎么补」：光列缺货清单，用户还得自己猜该种、该等还是该建厂
            for iid, n in sorted(unplanned.items(), key=lambda kv: -kv[1])[:3]:
                hint = _graph_hint(iid, ctx.stock_now, n)
                if hint:
                    ctx.notes.append(f"  · {hint}")
        else:
            ctx.notes.append("这一轮没有需要生产的东西（库存都没低于下限、订单也不缺货）")
    elif len(ctx.tasks) >= ctx.max_tasks:
        ctx.notes.append(f"已达到单轮任务上限 {ctx.max_tasks}，剩下的下一轮再说")
    return ctx.tasks, ctx.notes


def _makeable_items(factories: list) -> dict[int, list[int]]:
    """所有「有工厂能做」的产物 → `{item_id: [能做它的工厂 id …]}`。"""
    out: dict[int, list[int]] = {}
    for factory in factories or []:
        factory_id = num(getattr(factory, "id", None))
        if factory_id is None:
            continue
        for item_id in fl.factory_products(getattr(factory, "item_id", 0)):
            ids = out.setdefault(int(item_id), [])
            if int(factory_id) not in ids:
                ids.append(int(factory_id))
    return out


def _material_shortage(ctx: _PlanCtx, item_id: int, want_runs: int) -> dict[int, int]:
    """这件产物还想排 `want_runs` 锅，原料差多少 → `{原料 item_id: 缺多少件}`。

    ⚠ **必须扣在产**（地里还没熟的、厂里在做但没完工的）：只扣现有库存的话，
    「小麦库存 0、地里 8 株在长」会一直算成「缺 8」→ 每拍都再补种一遍，
    这是 2026-10-19「重复种小麦」的第二条来源（第一条是补货目标与出售上限不一致）。
    """
    out: dict[int, int] = {}
    for material in recipe(item_id):
        material_id = num(material.get("id"))
        if material_id is None:
            continue
        count = int(material.get("count") or 1)
        mid = int(material_id)
        missing = (want_runs * count
                   - int(ctx.stock_now.get(mid, 0))
                   - int(ctx.pending_now.get(mid, 0)))
        if missing > 0:
            out[mid] = missing
    return out


_useful_cache: dict[int, bool] = {}


def _useful_crop(item_id: int) -> bool:
    """这作物有下游用途吗（配方原料 / 饲料 / 建造）—— 只卖钱的先不占地。

    谱系算不出来（配置表缺/构建失败）就当作「有用」：宁可种，也别因为一个
    分析模块出问题让整片地空着。
    """
    key = int(item_id)
    if key in _useful_cache:
        return _useful_cache[key]
    try:
        import item_graph
        ok = bool(item_graph.consumers(key))
    except Exception:  # noqa: BLE001
        ok = True
    _useful_cache[key] = ok
    return ok


def _fill_crops(ctx: "_PlanCtx", cap: int, room_crops: int) -> None:
    """把低于**补货目标**的作物补种上 —— 与工厂排不排得满无关。

    用户 2026-10-19：「农田有空地，谷仓有待补货，为什么间隔很久都不种植」。
    以前补种只挂在「排产时发现缺原料」上：工厂一满就没有缺料，作物耗到 0 也不种，
    空地一直空着。作物的用途是喂产线，不该等产线开口才种。

    判据：`库存 + 在产 < fill_target(...)`，且这作物**有下游用途**；按生长时间升序
    （最快的先种，仓里回血最快），每种补到目标就换下一种 ——
    不会把几十块地全种成同一件东西。目标按 `fill_target` 的口径：
    上限优先、没上限用下限、两样都没填就不补（软顶只当天花板）。

    `room_crops` 是作物仓还剩多少件空间：种下去早晚要收进来，仓满了就别种了。
    """
    if not ctx.allow_plant:
        return
    empty = [row for row in ctx.fields if int(row.get("id") or 0) not in ctx.used_fields]
    if not empty or int(room_crops) <= 0:
        return
    # 种植**单独留一条额度**：工厂那 6 条排满时，不能顺手把「地还没种」也挤掉 ——
    # 2026-10-19 实测 Lv70：87 块空地、工厂每轮 6 条排满，`len(tasks) >= max_tasks`
    # 直接返回，结果一块地都不种。一条额度够种 36 块（`DEFAULT_MAX_FIELDS`），
    # 87 块三轮种完，也不会把单轮请求数抬太多。
    base_tasks = int(ctx.max_tasks)
    ctx.max_tasks = base_tasks + 1
    try:
        for info in pl.suggest_crops(ctx.level, ctx.wallet, limit=0):
            if len(ctx.tasks) >= ctx.max_tasks:
                break
            if len(ctx.used_fields) >= len(ctx.fields) or int(room_crops) <= 0:
                break
            item_id = num(info.get("item_id"))
            if item_id is None or not _useful_crop(int(item_id)):
                continue
            have = int(ctx.stock_now.get(int(item_id), 0))
            inflight = int(ctx.pending_now.get(int(item_id), 0))
            limit = fill_target(int(item_id), cap, ctx.policies_map)
            want = limit - have - inflight
            if want <= 0:
                continue
            made = _plan_crops(ctx, int(item_id), min(want, int(room_crops)))
            if made:
                room_crops = int(room_crops) - made * int(product_quantity(int(item_id)) or 1)
                ctx.notes.append(
                    f"补种 {name_of(item_id)} ×{made} 块（库存 {have}"
                    f"{f' + 在产 {inflight}' if inflight else ''} → 目标 {limit}）")
    finally:
        ctx.max_tasks = base_tasks


#: 仓库「快满」阈值：还剩不到 5% 的空间就不再往里排产（先卖 / 先交订单腾地方）
NEAR_FULL_RATIO = 0.05


def order_gaps(store) -> dict[int, int]:
    """订单**还缺多少** → `{item_id: 缺几件}`（补货通道的优先级来源）。

    口径与 `order_lover.shortage` / `priority_items` **完全一致**（这里是同一套规矩的
    只读副本，别另立一套）：只算「还没交、还能交」的单 —— 已完成（等领奖）与我们
    已提交（`stale_submit`）都不算需求，否则库存已经被扣过一次，再算会凭空多出缺口；
    倒计时中的单仍算需求（货可以先备着）；缺口按单累加。

    为什么需要它（2026-11-19 用户问「订单交得慢」）：补货通道原来**完全不看订单**，
    只按每个物品自己的上下限补 —— 于是「订单缺 8 件、但补货目标已经满足」时它一件都
    不排，订单就一直卡着等。现在订单缺口直接进排序与目标（见 `plan_fill`）。

    读不到订单板就当没有需求（不影响原来按上下限补货的行为）。
    """
    if store is None:
        return {}
    try:
        rows = store.order_board()
        have = stock(store)
    except Exception:  # noqa: BLE001 —— 读不到订单不该让补货挂掉
        return {}
    total: dict[int, int] = {}
    for row in rows or []:
        try:
            status = int(row.get("status") or 0)
            submitted = int(row.get("submitted") or 0)
        except (TypeError, ValueError):
            continue
        if status == 1 or submitted:
            continue                      # 已完成 / 我们已提交 → 不算需求
        for item in (row.get("items") or []):
            if not isinstance(item, dict):
                continue
            try:
                item_id = int(item.get("item_id"))
                count = int(item.get("count") or 0)
            except (TypeError, ValueError):
                continue
            if item_id <= 0 or count <= 0:
                continue
            total[item_id] = total.get(item_id, 0) + count
    return {item_id: total[item_id] - int(have.get(item_id, 0) or 0)
            for item_id in total
            if total[item_id] - int(have.get(item_id, 0) or 0) > 0}


def plan_fill(store, *, cap: int = DEFAULT_FILL_CAP, max_tasks: int = DEFAULT_MAX_TASKS,
              factories: list | None = None, fields: list | None = None,
              allow_plant: bool | None = None) -> tuple[list[Task], list[str]]:
    """**能生产就生产** → `(任务列表, 说明)`：按**耗时最短**优先补。

    用户 2026-10-18 的原话：「自动补货不是逐物品，能生产就生产，按最短时间来补货」；
    2026-10-19 补充：「如果没设置上限就补到下限，不要补到软顶」—— 所以「补到多少」
    改由 `fill_target()` 决定（上限 → 下限 → 都没设就不补），软顶只当天花板。

    与 `plan_production` 的分工：

    * `plan_production`：**订单驱动**（缺什么补什么，只碰开了 `auto_produce` 的物品）；
    * `plan_fill`：**补货驱动**（逐物品 `auto_produce` 不参与，只问三件事 ——
      厂里还有空位吗 / 原料够吗 / 这件到**补货目标**了吗）。

    排序键 `(整链耗时, 库存 + 在产, item_id)`：**整链**最短的先做（库存回补最快），
    一样快就先补更缺的。整链 = 自己的生产时间 + 缺料的上游时间（`item_graph.lead_time`）：
    苹果汁自己只要 2 小时，但苹果要长 16 小时，只按 2 小时排就会先排它、然后干等原料。
    每件产物「库存 + 在产」到 `fill_target()` 就停（你设的上限 / 下限），
    `cap` 只是天花板：上限填得比它高时仍按它封顶，避免一次把原料烧光。

    排完之后，把「因为缺原料没排满」的**作物**按生长时间升序补种（有空地、金币够才种）；
    动物产物（奶 / 蛋 / 毛）不归这条路管，交给喂养通道。
    """
    if store is None:
        return [], ["没有数据库，无法排产"]
    factory_rows = factories if factories is not None else factory_list(store)
    # **饲料厂不归「能生产就生产」管**（2026-10-19 用户要求「饲料厂转移到养殖栏」）。
    # 饲料是养殖的专属上游：缺多少 = 空闲动物数 − 现有 − 在产，由
    # `feed_lover_animals.plan_auto_round` 算，一次一锅 3 份。两边都排就会各排一锅，
    # 槽位与谷仓原料被吃双份；所以这里把饲料厂从「可生产工厂」里摘掉，
    # 页面的「待补货」也自然不再出现饲料（与真正会执行的计划同一份口径）。
    feed_notes: list[str] = []
    if factory_rows:
        kept_rows = [f for f in factory_rows
                     if not _is_feed_factory(getattr(f, "item_id", 0))]
        if len(kept_rows) != len(factory_rows):
            feed_notes.append("饲料厂不在补货范围：饲料缺多少归养殖页「自动喂养」算"
                              "（空闲动物数 × 每只 1 份，一锅 3 份）")
            factory_rows = kept_rows
    field_rows = fields if fields is not None else free_fields(store)
    ctx = _PlanCtx(stock_now=dict(stock(store)),
                   policies_map=policies(store),
                   factories=factory_rows,
                   fields=field_rows,
                   wallet=pl.wallet_of(store),
                   max_tasks=max(1, int(max_tasks)),
                   pending_now=dict(pending(store, factories=factory_rows)),
                   quiet_materials=True,
                   level=pl.level_of(store))
    # `None` = 按快照新鲜度自动判断（旧了就不种地，只排工厂）
    allow_plant = plant_allowed(store) if allow_plant is None else bool(allow_plant)
    ctx.allow_plant = allow_plant
    if feed_notes:
        ctx.notes += feed_notes
    makeable = _makeable_items(factory_rows)
    if not makeable:
        # 只有饲料厂时也是「没有能生产的东西」—— 把「饲料厂不归补货」说清楚，
        # 否则用户会以为漏了一座厂。
        return [], ["没有能生产的工厂（配方建筑还没建，或配置表里没有配方）"] + feed_notes

    cap = max(1, int(cap))

    # 仓库还有多少件空间 —— 排了收不进去就是白烧原料（货仓满了尤其常见）
    caps = capacity(store)
    used = usage(store)
    spare = {cat: (int(caps[cat]) - int((used.get(cat) or {}).get("used", 0)))
             for cat in caps}
    full_notes: set[int] = set()
    # 订单缺口（2026-11-19）：排序**先订单**、目标**按订单缺多少补**，
    # 而且不受「没设上下限就不补」和上限的限制 —— 上限本意是「别囤太多」，
    # 不是「订单缺货也不许做」。这就是「订单交得慢」的一半原因。
    need_by_order = order_gaps(store)
    if need_by_order:
        ctx.notes.append("订单缺口优先：" + "、".join(
            f"{name_of(iid)} 缺{n}" for iid, n in
            sorted(need_by_order.items(), key=lambda kv: (-kv[1], kv[0]))[:5]))
    # 仓库「快满」（剩余空间 < 5%）的分类：这一轮**不再往里排产** ——
    # 先让「自动出售」把超上限的卖掉、或先把订单交掉腾出空间，否则排了也收不进去。
    near_full = {cat for cat in caps
                 if int(caps[cat] or 0) > 0
                 and (int(caps[cat]) - int(spare.get(cat, 0))) / int(caps[cat]) > 1 - NEAR_FULL_RATIO}
    if near_full:
        ctx.notes.append(
            "仓库快满（" + "、".join(
                f"{CATEGORY_LABELS.get(cat, '仓库')} {used.get(cat, {}).get('used', 0)}"
                f"/{caps.get(cat)}" for cat in sorted(near_full))
            + "）—— 这一轮不再往里排产，先卖掉超上限的或先交订单腾地方")

    def _runs_of(item_id: int) -> int:
        return sum(int(t.runs or 0) for t in ctx.tasks
                   if t.kind == "produce" and int(t.item_id) == int(item_id))

    def _free_slots(item_id: int) -> int:
        total = 0
        for factory in ctx.factories:
            if int(getattr(factory, "id", 0)) not in makeable[item_id]:
                continue
            total += max(0, int(getattr(factory, "free_slots", 0) or 0)
                         - ctx.slots_used.get(int(factory.id), 0))
        return total

    # 排序只算一次（后面 `ctx.stock_now` 会被原料消耗改掉，不能拿来当排序键）
    # ⚠ 排序键从「自己的生产时间」升级为**整链耗时**：苹果汁自己 2 小时，
    # 但苹果要长 16 小时 —— 只按 2 小时排会先排它，然后干等一整天原料。
    # 库存够的原料不计时，所以有现货的产物仍然按自己的时间排（不会被拖慢）。
    _lead_cache: dict[int, int] = {}

    def _sort_time(iid: int) -> int:
        if iid not in _lead_cache:
            total = None
            try:
                import item_graph

                total = item_graph.lead_time(iid, stock=ctx.stock_now)
            except Exception:  # noqa: BLE001 —— 分析失败就退回自己的时间
                total = None
            _lead_cache[iid] = int(total) if total is not None else int(product_time_ms(iid) or 0)
        return _lead_cache[iid]

    order = sorted(makeable, key=lambda iid: (0 if int(need_by_order.get(iid, 0)) > 0 else 1,
                                              _sort_time(iid),
                                              int(ctx.stock_now.get(iid, 0))
                                              + int(ctx.pending_now.get(iid, 0)),
                                              iid))
    shortage: dict[int, int] = {}
    #: 这一轮的缺口是不是**全在养殖产物上**（本通道无能为力，等养殖通道收货）
    animal_gap = False
    skip = {"cap": 0, "slots": 0, "room": 0, "made": 0, "locked": 0, "noset": 0}
    # factory_id → (名字, 已占格, 总格)：只记「这件产物想进、但它已经没格」的厂。
    # 报「工厂满了（8/10 格）」是把**所有厂加起来**算的，跟用户眼前那一座毫无关系
    # （真库实测：5 座厂里 4 座 2/2 满、乳品厂空着 2 格，加起来 8/10 —— 看着像有空位）。
    full_factories: dict[int, tuple[str, int, int]] = {}

    def _remember_full(item_id: int) -> None:
        for factory in ctx.factories:
            fid = int(getattr(factory, "id", 0))
            if fid not in makeable[item_id]:
                continue
            free = int(getattr(factory, "free_slots", 0) or 0)
            if max(0, free - ctx.slots_used.get(fid, 0)) > 0:
                continue
            slots_all = int(getattr(factory, "capacity", 0) or 0)
            full_factories[fid] = (str(getattr(factory, "name", "") or fid),
                                   max(0, slots_all - free), slots_all)
    #: 因为等级没到被挡下的工厂产物（item_id, 需要等级）——只报不排
    locked_items: list[tuple[int, int]] = []
    for item_id in order:
        if ctx.room <= 0:
            break
        # 等级不够的产物**排不了**：服务端会回 20086「无法操作未解锁事物」。
        # 2026-10-19 实测：Lv70 的号每轮都排「芒果千层」（需 Lv73），白发一条请求，
        # 还把这一轮剩下的任务（含补种）全带停了。作物那条路早就有同样的防线
        # （见 `_plan_crops`），工厂这条一直没有。
        unlock = unlock_level(item_id)
        if ctx.level is not None and unlock is not None and int(unlock) > int(ctx.level):
            skip["locked"] += 1
            locked_items.append((item_id, int(unlock)))
            continue
        per_run = max(1, product_quantity(item_id))
        have = int(ctx.stock_now.get(item_id, 0))
        inflight = int(ctx.pending_now.get(item_id, 0))
        # 目标只看用户设的数：上限优先，没填上限就用下限；两样都没填 = 不补。
        # 软顶（20）只当天花板，**绝不当目标**（2026-10-19 用户：「如果没设置上限就补到
        # 下限，不要补到软顶」）。软顶比上限低时仍按软顶，避免一口气把原料烧光。
        limit = fill_target(item_id, cap, ctx.policies_map)
        # 订单缺的货：**不受「没设上下限」和上限的限制**（2026-11-19）。
        # 缺多少就补到「现有 + 在产 + 缺口」，这样订单才交得上。
        gap_for_order = int(need_by_order.get(item_id, 0))
        if gap_for_order > 0:
            limit = max(limit, have + inflight + gap_for_order)
        if limit <= 0:
            skip["noset"] += 1             # 没设上下限 → 不自动补（不再按软顶硬补）
            continue
        want = limit - have - inflight
        if want <= 0:
            skip["cap"] += 1               # 到目标了（库存 + 在产够用）
            continue
        category = category_of(item_id)
        if category in near_full:
            # 快满了 / 已经满了：先卖、先交订单，别往里塞（塞进去收不进来 = 白烧原料）
            if category not in full_notes:
                full_notes.add(category)
                state = "已满" if int(spare.get(category, 0)) <= 0 else "快满了"
                ctx.notes.append(f"{CATEGORY_LABELS.get(category, '仓库')}{state}"
                                 f"（{used.get(category, {}).get('used', 0)}"
                                 f"/{caps.get(category, '—')}）—— 先卖掉或用掉一些，"
                                 "或先交订单腾地方，排了也收不进去")
            continue
        if category in spare:
            # 仓库放不下就别排：产物收不进来等于白烧原料
            if spare[category] <= 0:
                if category not in full_notes:
                    full_notes.add(category)
                    ctx.notes.append(f"{CATEGORY_LABELS.get(category, '仓库')}已满"
                                     f"（{used.get(category, {}).get('used', 0)}"
                                     f"/{caps.get(category, '—')}）—— 排了也收不进去，"
                                     "先卖掉或用掉一些")
                continue
            want = min(want, spare[category])
            if want <= 0:
                skip["room"] += 1
                continue
        room_slots = _free_slots(item_id)
        if room_slots <= 0:
            skip["slots"] += 1             # 这座厂满了，等下一轮
            _remember_full(item_id)
            continue
        need_runs = min(math.ceil(want / per_run), room_slots)
        before = _runs_of(item_id)
        # `_plan_goods` 收的是**产量**；净需求已经扣过在产，这里再传净的（不会双扣）
        _plan_goods(ctx, item_id, need_runs * per_run, depth=1)
        made_runs = _runs_of(item_id) - before
        if made_runs and category in spare:
            spare[category] -= made_runs * per_run
        if made_runs < need_runs:
            for material_id, missing in _material_shortage(
                    ctx, item_id, need_runs - made_runs).items():
                shortage[material_id] = max(shortage.get(material_id, 0), int(missing))
        if made_runs:
            skip["made"] += 1
            ctx.notes.append(
                f"排产 {name_of(item_id)} ×{made_runs} 锅（约 {_human(product_time_ms(item_id))}，"
                f"库存 {have}{f' + 在产 {inflight}' if inflight else ''} → 目标 {limit}）")

    # 原料不够 → 补种（只补作物；工厂中间品上面已经排过，动物产物不归补货管）
    # 这里**不看**逐物品 `auto_produce`：补货是全局的，只要缺、有空地、金币够就种。
    #
    # `allow_plant=False` 是给**快照太旧**时用的：空地是过时信息，种到已经种过的地上
    # 只会换回一个 20006「农场状态错误」（2026-10-18 实测 6 条 plant 全被拒）。
    # 工厂排产不受影响 —— 它只要 factory_id + item_id，服务端自己校验槽位。
    if shortage and not allow_plant:
        ctx.notes.append("快照太旧，这轮只排工厂、不补种（等地块信息对齐后再种）")
    elif shortage:
        crops = {mid: miss for mid, miss in shortage.items()
                 if category_of(mid) == 1 and not is_tree_product(mid)}
        for item_id in sorted(crops, key=lambda iid: (product_time_ms(iid) or 0, iid)):
            if ctx.room <= 0 or len(ctx.used_fields) >= ctx.max_fields:
                break
            # 再夹一道补货目标：缺料要种，但别种到超过这件作物的上限
            # （超了也会被自动出售卖回去，等于白种一茬）
            room_to_target = (fill_target(item_id, cap, ctx.policies_map)
                              - int(ctx.stock_now.get(item_id, 0))
                              - int(ctx.pending_now.get(item_id, 0)))
            need = min(int(crops[item_id]), max(0, room_to_target))
            if need <= 0:
                continue
            made = _plan_crops(ctx, item_id, need)
            if made:
                ctx.notes.append(f"补种原料 {name_of(item_id)} ×{made} 块"
                                 f"（约 {_human(product_time_ms(item_id))}）")
        # 缺口按**来源**分两类写清楚，别一句「不是作物，补货通道不管它」把用户推走：
        # 作物 → 本通道立刻补种；养殖产物 → 本通道种不了也排不了，但要说清归谁、
        # 以及「为什么现在还没有」（动物在产 / 没动物）。
        animals = {mid: miss for mid, miss in shortage.items()
                   if item_source(mid)[0] == SOURCE_ANIMAL}
        trees = {mid: miss for mid, miss in shortage.items()
                 if item_source(mid)[0] == SOURCE_TREE}
        others = {mid: miss for mid, miss in shortage.items()
                  if item_source(mid)[0] not in (SOURCE_CROP, SOURCE_ANIMAL, SOURCE_TREE)}
        if animals:
            detail = "、".join(f"{name_of(mid)}×{miss}（{owner} 产出）"
                              for mid, miss in sorted(animals.items())
                              for owner in [item_source(mid)[1] or "动物"])
            ctx.notes.append(f"缺原料 {detail} —— 这些是**养殖产物**，归养殖通道："
                             "动物到点收一次才进仓库，本通道不种也不排")
            # 光说「归养殖通道」还不够：用户接着会问「等多久、要不要先做饲料」。
            # 谱系把整链和耗时摊开（最多 3 条，免得缺 8 样时刷屏）。
            for mid, miss in sorted(animals.items(), key=lambda kv: -kv[1])[:3]:
                hint = _graph_hint(mid, ctx.stock_now, miss)
                if hint:
                    ctx.notes.append(f"  · {hint}")
        if trees:
            detail = "、".join(f"{name_of(mid)}×{miss}（{owner} 产出）"
                              for mid, miss in sorted(trees.items())
                              for owner in [item_source(mid)[1] or "果树"])
            ctx.notes.append(f"缺原料 {detail} —— 这些是**果树 / 花丛产物**，"
                             "归**果园通道**：去「果园花圃」逐棵收获（或一键收全部可收），"
                             "本通道不种也不排")
        for material_id, missing in sorted(others.items()):
            ctx.notes.append(f"缺原料 {name_of(material_id)}×{missing}"
                             f"（{source_label(material_id)}，本轮已按最短时间排过）")
        animal_gap = bool(animals) and not crops

    # ---- 作物补货：工厂排满 / 排不出时，地也不能空着 -----------------------
    # 用户 2026-10-19：「农田有空地，谷仓有待补货，为什么间隔很久都不种植」。
    # 以前只有 `shortage`（排产时发现缺原料）才补种 —— 工厂一满就没有 shortage，
    # 于是作物一路耗到 0、空地一直空着。作物的用途是喂产线，不是等工厂缺了才种。
    if allow_plant and int(spare.get(1, 0)) > 0:
        _fill_crops(ctx, cap, int(spare.get(1, 0)))

    # 等级没到的产物每个都念一遍太吵：只报前 3 件，其余的折成「等 N 件」
    if locked_items:
        shown = "、".join(f"{name_of(iid)}（需 Lv{need}）" for iid, need in locked_items[:3])
        more = f" 等 {len(locked_items)} 件" if len(locked_items) > 3 else ""
        ctx.notes.append(f"跳过 {shown}{more} —— 当前 Lv{ctx.level} 还没解锁，"
                         "排了服务端也会拒（20086），等升级后自动就会排")

    _merge_tasks(ctx.tasks)

    if not ctx.tasks:
        # 说清楚**到底卡在哪**：「排不出东西」这四个字对用户毫无帮助
        if (skip["cap"] or skip["noset"]) and not (skip["slots"] or shortage):
            ctx.notes.append("这一轮不用排：能做的都到了各自的补货目标"
                             "（库存 + 在产够用；目标 = 你设的上限，"
                             "没填上限就用下限，软顶 "
                             f"{cap} 只当天花板）")
            if skip["noset"]:
                ctx.notes.append(
                    f"另有 {skip['noset']} 件**没设上下限** → 补货不再按软顶硬补它们"
                    "（以前没填就补到 " f"{cap}，纯属白烧原料）；"
                    "想让谁自动补，在仓库页给它填个下限或上限即可")
        elif skip["slots"] or skip["room"]:
            bits = []
            if skip["slots"]:
                if full_factories:
                    names = "、".join(f"{name} {used}/{all_} 格"
                                      for name, used, all_ in
                                      list(full_factories.values())[:3])
                    bits.append(f"工厂满了（{names}）")
                else:
                    bits.append("工厂没有空位")
            if skip["room"]:
                bits.append("仓库放不下")
            if shortage and not animal_gap:
                bits.append("原料不够（见下面的缺料清单）")
            ctx.notes.append("这一轮没排：" + "、".join(bits) + "（等收掉/卖掉一批下一拍继续）")
            if animal_gap:
                # 别把「养殖产物没到货」混进「工厂满了」那一句：两者的等待对象完全不同
                ctx.notes.append("另外缺的养殖产物不归本通道排 —— 养殖通道一收到就进仓库，"
                                 "下一拍这边就能拿它做原料")
        elif shortage:
            if animal_gap:
                ctx.notes.append("这一轮只差养殖产物：种不了也排不了，"
                                 "等养殖通道把动物产物收进仓库就能接着排")
            else:
                ctx.notes.append("这一轮只差原料：缺的作物下面列了，种下去下一轮就能排")
        else:
            ctx.notes.append(f"这一轮没有能排的（软顶 {cap} / 厂位 / 原料都不拦，但配置表里没有可做的产物）")
    elif len([t for t in ctx.tasks if t.kind != "plant"]) >= ctx.max_tasks:
        # 只看工厂/出售任务：种植单独留了 1 条额度，任务总数可能比 max_tasks 多 1
        ctx.notes.append(f"工厂任务已到单轮上限 {ctx.max_tasks}，剩下的下一轮再说")
    return ctx.tasks, ctx.notes


# ---------------------------------------------------------------------------
# 六、出售计划（不发包）
# ---------------------------------------------------------------------------

@dataclass
class SaleTask:
    item_id: int
    count: int
    category: int = 2
    note: str = ""

    @property
    def name(self) -> str:
        return name_of(self.item_id)

    def describe(self) -> str:
        return f"出售 {self.name} ×{self.count}（保留上限）"


def plan_sales(store, *, policies_map: dict[int, Policy] | None = None,
               stock_now: dict[int, int] | None = None) -> tuple[list[SaleTask], list[str]]:
    """算出该卖什么 → `(出售任务, 说明)`；只卖 `auto_sell` 且**高于上限**的部分。"""
    facts = policies_map if policies_map is not None else policies(store)
    stock_now = stock_now if stock_now is not None else stock(store)
    tasks: list[SaleTask] = []
    notes: list[str] = []
    for policy in sorted(facts.values(), key=lambda p: p.item_id):
        if not policy.auto_sell or policy.max_count <= 0:
            continue
        have = int(stock_now.get(policy.item_id, 0))
        extra = have - policy.max_count
        if extra <= 0:
            continue
        count = min(extra, MAX_SELL_PER_ITEM)
        tasks.append(SaleTask(item_id=policy.item_id, count=count, category=policy.category))
        notes.append(f"{policy.name} 库存 {have} > 上限 {policy.max_count} → 卖 {count}")
    if not tasks:
        notes.append("没有高于上限的物品要卖")
    return tasks, notes


# ---------------------------------------------------------------------------
# 七、执行：生产任务 / 出售（唯一发包处）
# ---------------------------------------------------------------------------

@dataclass
class ExecReport:
    """一次执行的结果（dry-run 也返回同一形状，界面照它显示）。"""

    dry_run: bool = True
    sent: int = 0
    done: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    paths: list[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        return (f"{'（dry-run）' if self.dry_run else ''}请求 {self.sent} 条 ｜ "
                f"完成 {len(self.done)} 项"
                + (f" ｜ 失败 {len(self.errors)}" if self.errors else ""))

    def lines(self) -> list[str]:
        out = [f"  ✓ {line}" for line in self.done]
        out += [f"  · {line}" for line in self.notes]
        out += [f"  ✗ {line}" for line in self.errors]
        return out


def _emit(sink, text: str) -> None:
    if sink is not None:
        try:
            sink(text)
        except Exception:  # noqa: BLE001 —— 回显失败不该影响主流程
            pass


def _pause(delay: tuple[float, float], sleep) -> None:
    low, high = delay
    if high <= 0:
        return
    sleep(random.uniform(max(0.0, low), max(low, high)))


def run_tasks(store, tasks: list[Task], *, send: bool = False,
              token: str | None = None, fv: str | None = None,
              timeout: float = 20.0, use_proxy: bool = False, sender=None,
              delay: tuple[float, float] = DEFAULT_DELAY, sleep=time.sleep,
              sink=None) -> ExecReport:
    """执行生产任务：工厂一锅一条请求、农田一批（≤12 块）一条请求。

    `send=False` 只把「将要发的请求」算出来（签名照算），一个字节都不发。
    """
    report = ExecReport(dry_run=not send)
    if not tasks:
        report.notes.append("没有要执行的生产任务")
        return report
    if send and store is None:
        report.errors.append("没有可用数据库（--no-db），回写不了 —— 拒绝执行")
        return report

    for index, task in enumerate(tasks):
        if index and send:
            _pause(delay, sleep)
        if task.kind == "produce":
            _run_produce(store, task, report, send=send, token=token, fv=fv,
                         timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
        elif task.kind == "plant":
            _run_plant(store, task, report, send=send, token=token, fv=fv,
                       timeout=timeout, use_proxy=use_proxy, sender=sender, sink=sink)
        else:
            report.errors.append(f"不认识的任务类型 {task.kind!r}")
        if report.errors and not send:
            break
    return report


def _run_produce(store, task: Task, report: ExecReport, *, send: bool, token, fv,
                 timeout, use_proxy, sender, sink) -> None:
    factories = {int(f.id): f for f in factory_list(store)}
    factory = factories.get(int(task.factory_id or 0))
    if factory is None:
        report.errors.append(f"找不到工厂 {task.factory_id}（快照可能已变）")
        return
    try:
        batch = fl.plan_produce(factory, task.item_id, token=token, fv=fv)
        fl.verify_batch(batch, token=token, fv=fv)
    except SystemExit as exc:
        report.errors.append(str(exc).strip())
        return
    if not send:
        report.done.append(f"{task.describe()} ｜ 请求 ts={batch.ts}（dry-run 未发送）")
        return
    _emit(sink, f"→ {factory.name} #{factory.id} 排产 {task.name}×{task.runs}…")
    send_one = sender or fl.send_batch
    try:
        _req, _resp, status, payload, req_path, resp_path = send_one(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001
        report.errors.append(f"{task.name} 排产请求失败（不重试）：{type(error).__name__}: {error}")
        return
    report.sent += 1
    report.paths += [req_path, resp_path]
    try:
        doc = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        report.errors.append(f"{task.name} 排产响应不是 JSON（HTTP {status}）")
        return
    if status != 200 or (isinstance(doc, dict) and doc.get("result") != 1):
        code = doc.get("result") if isinstance(doc, dict) else None
        line = (f"{task.name} 排产未被受理（HTTP {status} result={code}"
                f"{('，' + fl.factory_result_note(code)) if fl.factory_result_note(code) else ''}）")
        if num(code) in BENIGN_PRODUCE_CODES:
            # 厂位满 / 仓库满 / 建造中：不是「程序错了」，别把整轮记成失败（会触发通道退避，
            # 把后面的删单与提交一起拖慢）。这类原因下一轮自然会好。
            report.notes.append(line + " —— 良性跳过，不算失败")
        else:
            report.errors.append(line)
        return
    applied = fl.apply_factory_produce_response(store, doc, source=f"store-policy:{batch.ts}",
                                               note=f"{factory.name} 自动补货")
    report.done.append(f"{task.describe()}（已受理）")
    for error in applied.errors:
        report.errors.append(f"{task.name} 回写：{error}")


def _run_plant(store, task: Task, report: ExecReport, *, send: bool, token, fv,
               timeout, use_proxy, sender, sink) -> None:
    ids = set(int(x) for x in task.field_ids)
    rows = [row for row in store.table_rows("farm_field") if int(row.get("id") or 0) in ids]
    if not rows:
        report.errors.append(f"找不到地块 {sorted(ids)[:5]}（可能已经种上了）")
        return
    plans = pl.chunk_plans(task.item_id, rows)
    if not send:
        report.done.append(f"{task.describe()} ｜ 将发 {len(plans)} 条请求（dry-run 未发送）")
        return
    send_one = sender or pl.send_batch
    for index, plan in enumerate(plans):
        if index:
            time.sleep(random.uniform(1.5, 3.5))
        try:
            batch = pl.plan_batch(plan, token=token, fv=fv)
            pl.verify_batch(batch, token=token, fv=fv)
        except SystemExit as exc:
            report.errors.append(str(exc).strip())
            return
        _emit(sink, f"→ 种 {plan.name} {plan.count} 块 ts={batch.ts}")
        try:
            _req, _resp, status, payload, req_path, resp_path = send_one(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001
            report.errors.append(f"种植请求失败（不重试）：{type(error).__name__}: {error}")
            return
        report.sent += 1
        report.paths += [req_path, resp_path]
        try:
            doc = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            report.errors.append(f"种植响应不是 JSON（HTTP {status}）")
            return
        if status != 200 or (isinstance(doc, dict) and doc.get("result") != 1):
            code = doc.get("result") if isinstance(doc, dict) else None
            report.errors.append(f"种植未被受理（HTTP {status} result={code}）")
            return
        applied = pl.apply_plant_response(store, doc, sent_ids=tuple(plan.ids),
                                          item_id=task.item_id,
                                          source=f"store-policy:{batch.ts}",
                                          note="自动补种")
        for error in applied.errors:
            report.errors.append(f"种植回写：{error}")
    report.done.append(f"{task.describe()}（已受理）")


# ---- 出售（market/sale）----

@dataclass
class SaleBatch:
    """一条将要发出的出售请求（dry-run 也照算，含新 ts 与签名）。"""

    item_id: int
    count: int
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str

    @property
    def stem(self) -> str:
        return f"{SOURCE_SALE}-{self.ts}-{self.item_id}"


def plan_sale_batch(item_id: object, count: object, *, token: str | None = None,
                    fv: str | None = None, ts: int | None = None) -> SaleBatch:
    """**不发包**，把「将要把这件物品卖掉」的请求算清楚（参数只有 item_id + count）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"item_id": int(num(item_id) or 0), "count": int(num(count) or 0)}
    body, body_params, used_ts = lover_api.build_signed_body(ENDPOINT_SALE, params, real_token,
                                                            used_fv, ts=ts)
    return SaleBatch(item_id=params["item_id"], count=params["count"], params=params, body=body,
                     ts=used_ts, signing_payload=lover_api.signing_payload(ENDPOINT_SALE, body_params),
                     request_text=lover_api.build_request_text(ENDPOINT_SALE, body)
                     .replace(real_token, credentials.mask(real_token)))


def verify_sale_batch(batch: SaleBatch, *, token: str | None = None,
                      fv: str | None = None) -> None:
    """发送前自洽校验：从 body 反推参数重算签名，必须与 body 里的 sig 一致。"""
    body_params: dict = {}
    for chunk in batch.body.split("&"):
        key, _, value = chunk.partition("=")
        body_params[key] = value
    again = lover_api.signing_payload(ENDPOINT_SALE, body_params)
    if again != batch.signing_payload or not batch.body.endswith(f"&sig={body_params.get('sig')}"):
        raise SystemExit("✗ 内部错误：出售请求 body 与签名不自洽，已中止（没有发出任何请求）")


def send_sale(batch: SaleBatch, timeout: float = 20.0,
              use_proxy: bool = False) -> tuple[str, str, int, str, Path, Path]:
    """发一条出售请求（不重试），原始报文落盘 + 记操作日志。"""
    request_text, response_text, status, payload = lover_api.post_raw(
        PATH_SALE, batch.body, timeout, use_proxy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    req_path = OUT_DIR / f"{batch.stem}.req.txt"
    resp_path = OUT_DIR / f"{batch.stem}.resp.txt"
    req_path.write_text(request_text + "\n", encoding="utf-8")
    resp_path.write_text(response_text + "\n", encoding="utf-8")
    journal.record(kind="sale", action=f"出售 {label_of(batch.item_id)} ×{batch.count}",
                   endpoint=PATH_SALE, request_text=request_text, response_text=response_text,
                   status=status, payload=payload, req_path=req_path, resp_path=resp_path,
                   note=batch.stem)
    return request_text, response_text, status, payload, req_path, resp_path


def parse_sale(doc: object) -> dict:
    """出售响应 → `{"gold_inc": int|None, "cost": {item_id: count}, "op_time": int|None}`。

    没有出售抓包，所以这里按**通用响应形状**兜底：金币可能在 msg 103 的 `gold_inc`、
    也可能在任意消息的 `gold` 上；扣货看 msg 102 的 `items_cost`。
    """
    gold = None
    cost: dict[int, int] = {}
    op_time = None
    messages = doc.get("messages") if isinstance(doc, dict) else None
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        op_time = op_time or num(msg.get("op_time"))
        for key in ("gold_inc", "gold", "gold_coin", "gold_add"):
            value = num(msg.get(key))
            if value is not None:
                gold = value if gold is None else gold + value
                break
        if num(msg.get("msg_type")) == 102:
            for item in msg.get("items_cost") or []:
                item_id = num((item or {}).get("item_id"))
                if item_id is not None:
                    cost[item_id] = cost.get(item_id, 0) + int(num(item.get("count")) or 0)
    return {"gold_inc": gold, "cost": cost, "op_time": op_time}


def apply_sale(store, doc: object, *, task: SaleTask, request_ts: int | None = None,
               note: str = "") -> dict:
    """把出售响应回写：扣库存 + 金币入账 + 流水（幂等键 `sale:<ts>:<item_id>`）。

    返回 `{"ok": bool, "sold": n, "gold": n, "errors": [...], "notes": [...]}`。
    """
    out = {"ok": False, "sold": 0, "gold": 0, "errors": [], "notes": []}
    if not isinstance(doc, dict) or doc.get("result") != 1:
        out["errors"].append(f"服务端没有受理（result={(doc or {}).get('result') if isinstance(doc, dict) else '?'}）")
        return out
    if store is None:
        out["errors"].append("没有可用数据库（--no-db），不回写")
        return out
    parsed = parse_sale(doc)
    key = f"{SOURCE_SALE}:{request_ts or parsed['op_time'] or 'unknown'}:{task.item_id}"
    if store.query("SELECT id FROM sale_log WHERE source = ?", (key,)):
        out["notes"].append("这条出售已经入过账（幂等键命中），不重复扣")
        out["ok"] = True
        return out

    sold = int(parsed["cost"].get(task.item_id) or 0) or int(task.count)
    rows = store.table_rows("farm_warehouse_item", where={"item_id": task.item_id})
    if rows:
        row = max(rows, key=lambda r: int(num(r.get("count")) or 0))
        before = int(num(row.get("count")) or 0)
        after = max(0, before - sold)
        store.update_row("farm_warehouse_item",
                         {"category": num(row.get("category")), "item_id": task.item_id},
                         {"count": after}, endpoint=PATH_SALE, status="applied",
                         note=f"自动出售 -{sold}")
        out["sold"] = sold
        if after == 0:
            out["notes"].append(f"{task.name} 已卖空（行保留为 0，下次取数会自然清掉）")
    else:
        out["notes"].append(f"仓库里没有 {task.name} 的行，跳过扣减")

    gold = int(parsed["gold_inc"] or 0)
    if gold:
        owner = store.scalar_owner("gold_coin")
        if owner is None:
            out["notes"].append("快照里没有 gold_coin 标量，金币没有写回")
        else:
            seg, value = owner
            store.set_scalar(seg, "gold_coin", int(num(value) or 0) + gold,
                             endpoint=PATH_SALE, status="applied",
                             note=f"出售 {task.name} +{gold}")
            out["gold"] = gold
    store.log_sale(item_id=task.item_id, count=sold, gold_inc=gold or None,
                   op_time=parsed["op_time"], source=key,
                   note=note or "自动出售（高于上限）")
    out["ok"] = True
    return out


def sell_items(store, tasks: list[SaleTask], *, send: bool = False,
               token: str | None = None, fv: str | None = None, timeout: float = 20.0,
               use_proxy: bool = False, sender=None,
               delay: tuple[float, float] = DEFAULT_DELAY, sleep=time.sleep,
               sink=None) -> ExecReport:
    """执行出售任务（一次一条，每次之间随机抖动）。"""
    report = ExecReport(dry_run=not send)
    if not tasks:
        report.notes.append("没有要出售的物品")
        return report
    if send and store is None:
        report.errors.append("没有可用数据库（--no-db），回写不了 —— 拒绝执行")
        return report
    send_one = sender or send_sale
    for index, task in enumerate(tasks):
        if index and send:
            _pause(delay, sleep)
        try:
            batch = plan_sale_batch(task.item_id, task.count, token=token, fv=fv)
            verify_sale_batch(batch, token=token, fv=fv)
        except SystemExit as exc:
            report.errors.append(str(exc).strip())
            return report
        if not send:
            report.done.append(f"{task.describe()} ｜ 请求 ts={batch.ts}（dry-run 未发送）")
            continue
        _emit(sink, f"→ 出售 {task.name}×{task.count} ts={batch.ts}")
        try:
            _req, _resp, status, payload, req_path, resp_path = send_one(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001
            report.errors.append(f"{task.name} 出售失败（不重试）：{type(error).__name__}: {error}")
            return report
        report.sent += 1
        report.paths += [req_path, resp_path]
        try:
            doc = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            report.errors.append(f"{task.name} 出售响应不是 JSON（HTTP {status}）")
            return report
        if status != 200 or (isinstance(doc, dict) and doc.get("result") != 1):
            code = doc.get("result") if isinstance(doc, dict) else None
            report.errors.append(f"{task.name} 出售未被受理（HTTP {status} result={code}）")
            return report
        applied = apply_sale(store, doc, task=task, request_ts=batch.ts)
        if applied["ok"]:
            report.done.append(f"{task.describe()}（进账 {applied['gold']} 金币）")
        for error in applied["errors"]:
            report.errors.append(error)
        report.notes += applied["notes"]
    return report


# ---------------------------------------------------------------------------
# 八、自检
# ---------------------------------------------------------------------------

def selftest() -> int:
    """自检：配置读写 / 库存口径 / 三条删单规则 / 生产计划不重复扣料 / 出售签名。"""
    import tempfile

    import lover_db

    total = 0
    failed = 0

    def check(title: str, ok: object, detail: str = "") -> None:
        nonlocal total, failed
        total += 1
        if ok:
            print(f"  ✓ {title}")
        else:
            failed += 1
            print(f"  ✗ {title}  {detail}")

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "policy.sqlite3"
        with lover_db.Store(db_path) as store:
            check("schema 版本已到 v10", lover_db.SCHEMA_VERSION >= 10,
                  str(lover_db.SCHEMA_VERSION))
            check("item_policy 表存在", bool(store.query(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='item_policy'")))
            check("sale_log 表存在", bool(store.query(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sale_log'")))

            store.save_snapshot({"result": 1, "messages": [
                {"msg_type": 2, "gold_coin": 500, "level": 11,
                 "crops_capacity": 75, "goods_capacity": 75},
                {"msg_type": 3, "warehouses": [
                    {"category": 1, "items": [{"item_id": 201001, "count": 20},
                                              {"item_id": 201002, "count": 2}]},
                    {"category": 2, "items": [{"item_id": 204001, "count": 3}]}]},
                {"msg_type": 4, "fields": [
                    {"id": 1, "x": 1, "y": 1, "plant_item_id": -1, "plant_time": -1},
                    {"id": 2, "x": 2, "y": 1, "plant_item_id": -1, "plant_time": -1},
                    {"id": 3, "x": 3, "y": 1, "plant_item_id": 201001, "plant_time": 1,
                     "left_time": 60000}]},
                {"msg_type": 6, "factories": [
                    {"id": 900, "item_id": 105003, "capacity": 2, "products": []}]},
            ]}, {"taken_ms": int(time.time() * 1000)}, source="selftest", kind="selftest")

            # ---- 库存 / 容量 ----
            check("库存跨分类求和", stock(store).get(201001) == 20, str(stock(store)))
            check("容量读基础段标量", capacity(store) == {1: 75, 2: 75}, str(capacity(store)))
            check("占用按分类拆开", usage(store)[1]["used"] == 22 and usage(store)[2]["used"] == 3,
                  str(usage(store)))
            check("仓库归属：201001→谷仓、204001→货仓",
                  kind_of(201001) == KIND_BARN and kind_of(204001) == KIND_STORE)

            # ---- 策略读写 ----
            seeded = seed_policies(store)
            check("种子策略覆盖两个仓库", seeded >= 5 and len(policies(store)) == seeded,
                  f"seeded={seeded}")
            policy = save_policy(store, 201001, min_count=30, max_count=60,
                                 auto_produce=True, auto_sell=False)
            check("保存策略：下限/上限/自动生产", (policy.min_count, policy.max_count,
                                                policy.auto_produce) == (30, 60, True),
                  policy.describe())
            check("越界：下限 > 上限要报错", _raises(lambda: save_policy(
                store, 201001, min_count=70, max_count=60)))
            check("未配置物品按默认值兜底（自动开关关）",
                  policy_of(store, 201099).configured is False
                  and policy_of(store, 201099).auto_produce is False,
                  str(policy_of(store, 201099)))

            # ---- 移出监控（有库存也不再自动冒回清单）----
            check("一开始没有「移出监控」名单", hidden_items(store) == set(),
                  str(hidden_items(store)))
            store.drop_item_policy(201002)
            hide_item(store, 201002)
            check("移出监控：策略行删掉 + 记进隐藏名单",
                  not policy_of(store, 201002).configured and 201002 in hidden_items(store),
                  str(hidden_items(store)))
            check("隐藏名单可重复记（幂等）",
                  hide_item(store, 201002) == hidden_items(store) == {201002})
            save_policy(store, 201002, min_count=0, max_count=20, auto_produce=True)
            check("手动保存策略 = 重新纳入监控（自动解隐藏）",
                  201002 not in hidden_items(store) and policy_of(store, 201002).configured,
                  str(hidden_items(store)))
            hide_item(store, 201002)
            check("解隐藏是精确操作，不误伤别的物品",
                  unhide_item(store, 201002) == set() and hidden_items(store) == set())

            # ---- 加入监控下拉：0 库存 + 未解锁的也必须进「目录」----
            # （用户原话：仓库要能把「数量为 0 且未解锁」的物品也加进清单）
            lv = pl.level_of(store)
            stock_now = stock(store)
            locked_empty = next((i for cat in (1, 2)
                                 for i in catalog_items(cat, max_level=None)
                                 if (unlock_level(i) or 0) > (lv or 0)
                                 and stock_now.get(i, 0) == 0), None)
            check("配置表里存在「0 库存 + 未解锁」的道具（验这条的前提）",
                  locked_empty is not None, f"Lv{lv}")
            cands = monitor_candidates(store)
            check("加入监控候选含「0 库存 + 未解锁」的道具",
                  locked_empty is not None and locked_empty in cands,
                  f"{locked_empty} ｜ 候选 {len(cands)} 件")
            hint_text = (candidate_hint(locked_empty, stock_now, level=lv).strip()
                         if locked_empty is not None else "")
            check("下拉标签把未解锁写出来（※未解锁(LvN)）",
                  hint_text.startswith("※未解锁(Lv"), hint_text)
            check("include_locked=False 退回「只列能搞到的」",
                  locked_empty is not None
                  and locked_empty not in monitor_candidates(store, include_locked=False),
                  str(len(monitor_candidates(store, include_locked=False))))

            # ---- 订单规则 ----
            check("默认规则：2 小时 / 零库存删 / 空名单",
                  rules(store) == {"blacklist": [], "max_hours": DEFAULT_MAX_HOURS,
                                   "delete_zero": True}, str(rules(store)))
            add_blacklist(store, 202001)
            check("加名单：202001 在名单里", rules(store)["blacklist"] == [202001],
                  str(rules(store)))
            remove_blacklist(store, 202001)
            check("移出名单", rules(store)["blacklist"] == [], str(rules(store)))
            check("小时数夹到 0.5~24", save_rules(store, max_hours=99)["max_hours"] == 24,
                  str(rules(store)))

            # ---- 三条删单规则 ----
            facts = policies(store)
            save_policy(store, 204001, min_count=0, max_count=20, auto_produce=True)
            save_policy(store, 201002, min_count=0, max_count=20, auto_produce=True)
            facts = policies(store)
            factories = factory_list(store)
            fields = [int(row["id"]) for row in free_fields(store)]
            check("空地识别：只有 2 块空地（第 3 块已种）", fields == [1, 2], str(fields))

            order_ok = {"order_id": 1, "items": [{"item_id": 201001, "count": 5}]}
            verdict = judge_order(order_ok, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则：库存够 → 不删", verdict["delete"] is False, str(verdict))

            order_black = {"order_id": 2, "items": [{"item_id": 201001, "count": 5},
                                                    {"item_id": 202001, "count": 1}]}
            add_blacklist(store, 202001)
            verdict = judge_order(order_black, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 1：名单命中 → 删", verdict["delete"] is True and "名单" in verdict["reasons"][0],
                  str(verdict))
            remove_blacklist(store, 202001)

            order_zero = {"order_id": 3, "items": [{"item_id": 202001, "count": 1}]}
            verdict = judge_order(order_zero, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 2：库存 0 且不自动生产 → 删",
                  verdict["delete"] is True and "零库存" in verdict["reasons"][0], str(verdict))

            # ---- 三量：在产不是「零库存」——20 件在产的单子不该被删 ----
            order_zero_pending = {"order_id": 7, "items": [{"item_id": 202001, "count": 1}]}
            verdict = judge_order(order_zero_pending, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store),
                                  pending_now={202001: 3})
            check("三量：库存 0 但在产 3 → 不按「零库存」删单",
                  not any("零库存" in r for r in verdict["reasons"]), str(verdict))

            order_zero_auto = {"order_id": 4, "items": [{"item_id": 201002, "count": 1}]}
            verdict = judge_order(order_zero_auto, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 2 反例：库存 0 但开了自动生产 → 不按这条删",
                  not any("零库存" in r for r in verdict["reasons"]), str(verdict))

            # 面包 204001：3 分/锅、每锅 1 个；订单要 30 个 → 缺口 27
            # 2 个空位 → 14 波 ×3 分 = 42 分，再加上缺 81 份小麦（20 库存、2 块空地）
            # 41 波 ×2 分 = 82 分 → 合计约 2.2 小时
            save_rules(store, max_hours=0.5)
            order_slow = {"order_id": 5, "items": [{"item_id": 204001, "count": 30}]}
            verdict = judge_order(order_slow, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 3：预计 2.2 小时 > 0.5 小时 → 删",
                  verdict["delete"] is True and "预计" in verdict["reasons"][0],
                  f"{verdict} facts={facts.get(204001)}")
            save_rules(store, max_hours=3.0)
            verdict = judge_order(order_slow, stock_now=stock(store), policies_map=facts,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 3 反例：上限 3 小时 → 2.2 小时不删", verdict["delete"] is False, str(verdict))
            save_rules(store, max_hours=DEFAULT_MAX_HOURS)

            # ---- 规则 3 的「估时」不看自动生产开关（2026-10-19 修）----
            # 以前：没开自动生产的物品直接跳过 → hours=None → 永远不删
            #       → 用户报「剩余生产时间大于 n 小时没生效」。
            save_policy(store, 204001, min_count=0, max_count=20, auto_produce=False)
            facts_off = policies(store)
            save_rules(store, max_hours=0.5)
            verdict = judge_order(order_slow, stock_now=stock(store), policies_map=facts_off,
                                  factories=factories, fields=fields, rules_map=rules(store))
            check("规则 3 不看自动生产开关：关着也算时间、超阈值照样删",
                  verdict["delete"] is True and any(r.startswith("预计") for r in verdict["reasons"]),
                  str(verdict))
            save_rules(store, max_hours=DEFAULT_MAX_HOURS)
            save_policy(store, 204001, min_count=0, max_count=20, auto_produce=True)

            # ---- 估时口径：总地块数 / 无产线按单槽位 / 建造中不算产能 ----
            check("作物估时用**总地块数**：空地 0 也估得出（不是一句「估不出」）",
                  estimate_ms(201001, 10, stock_now={}, policies_map=facts,
                              factories=factories, fields=[], field_total=2) is not None)
            check("作物估时：连地块都没有才算估不出",
                  estimate_ms(201001, 10, stock_now={}, policies_map=facts,
                              factories=factories, fields=[], field_total=0) is None)
            pig_ms = estimate_ms(202003, 1, stock_now={}, policies_map=facts, factories=[],
                                 fields=[])
            check("本地没有产线：按单槽位估（猪肉 ≥ 4 小时/份，不再 None）",
                  pig_ms is not None and pig_ms >= 4 * 3_600_000,
                  str(pig_ms))

            class _Line:
                """假产线：`building` 决定它算不算产能。"""

                def __init__(self, building: bool, capacity: int = 2) -> None:
                    self.id = 902 if building else 903
                    self.item_id = 105003
                    self.capacity = capacity
                    self.products = []
                    self.building = building

                @property
                def free_slots(self) -> int:
                    return 0 if self.building else self.capacity

            two_runs = 2 * product_time_ms(204001)      # 2 个面包、单槽位 = 两锅
            check("建造中的工厂不算产能（2 个面包按 1 槽位估 = 两锅时间）",
                  estimate_ms(204001, 2, stock_now={}, policies_map=facts,
                              factories=[_Line(building=True)], fields=[]) == two_runs,
                  str(estimate_ms(204001, 2, stock_now={}, policies_map=facts,
                                  factories=[_Line(building=True)], fields=[])))
            check("建好的工厂照常算产能（2 槽位 → 1 锅时间）",
                  estimate_ms(204001, 2, stock_now={}, policies_map=facts,
                              factories=[_Line(building=False)], fields=[])
                  == product_time_ms(204001))
            check("20083「建造还未完成」认得出来，且算良性拒绝（不拖垮整轮）",
                  num(20083) in BENIGN_PRODUCE_CODES
                  and "建造" in fl.factory_result_note(20083),
                  fl.factory_result_note(20083))

            # ---- 生产计划：订单缺货 → 排产，且原料只扣一次 ----
            tasks, notes = plan_production(store, demand={204001: 5}, policies_map=facts)
            produce = [t for t in tasks if t.kind == "produce"]
            check("订单缺货 → 给糕点铺排产（缺口 2 个，1 锅/次，最多 2 个空位）",
                  bool(produce) and produce[0].factory_id == 900 and produce[0].runs == 2,
                  str([t.describe() for t in tasks]) + str(notes))
            tasks2, _ = plan_production(store, demand={204001: 5}, policies_map=facts)
            check("计划幂等：同库存同需求算出同一批任务（不会越算越多）",
                  [t.runs for t in tasks2 if t.kind == "produce"] == [2],
                  str([t.runs for t in tasks2]))

            # ---- 火车：单节车厢需求可能超过物品上限 → `demand_cap="demand"` 临时无视上限 ----
            # 用户 2026-10-19 的原话：「单车厢需求物品量可能超过设定的物品上限，
            # 此时检测到火车需求商品时物品量上限暂时以生产到车厢需求量为上限」。
            have_204 = int(stock(store).get(204001, 0))
            save_policy(store, 204001, min_count=0, max_count=1, auto_produce=True)
            facts_cap1 = policies(store)
            t_cap, n_cap = plan_production(store, demand={204001: have_204 + 2},
                                           policies_map=facts_cap1)
            # ⚠ 2026-11-19 改口径（用户：「订单缺口可以突破上限」）：
            # 以前这里断言「缺口 2 也只排 1 锅」，于是「上限 13、订单缺 15」永远差 2 件、
            # 订单一直交不上。上限只是「别囤太多」，订单缺多少就得做多少。
            check("上限=1：订单口径**不再按上限截断**，按缺口排 2 锅（订单要交得上）",
                  [t.runs for t in t_cap if t.kind == "produce"] == [2],
                  str([t.runs for t in t_cap]) + str(n_cap))
            t_dem, n_dem = plan_production(store, demand={204001: have_204 + 2},
                                           policies_map=facts_cap1,
                                           demand_cap=DEMAND_CAP_DEMAND)
            check("上限=1：火车口径临时无视上限，排到车厢需求 2 件",
                  [t.runs for t in t_dem if t.kind == "produce"] == [2],
                  str([t.runs for t in t_dem]) + str(n_dem))
            # 没设过策略行也要补（以前 `policy is None` 直接跳过 → 缺口永远补不上）
            save_policy(store, 204001, min_count=0, max_count=0, auto_produce=True)
            facts_cap0 = {k: v for k, v in policies(store).items() if k != 204001}
            t_nopolicy, n_nopolicy = plan_production(
                store, demand={204001: int(stock(store).get(204001, 0)) + 2},
                policies_map=facts_cap0)
            check("**没有策略行**的货：订单缺货照样排产（不再因为「没设上下限」补不上）",
                  [t.runs for t in t_nopolicy if t.kind == "produce"] == [2],
                  str([t.runs for t in t_nopolicy]) + str(n_nopolicy))
            save_policy(store, 204001, min_count=0, max_count=9, auto_produce=False)
            t_off, n_off = plan_production(
                store, demand={204001: int(stock(store).get(204001, 0)) + 2},
                policies_map=policies(store))
            check("用户**显式关掉**自动生产的货：订单缺也不排（尊重开关）",
                  not [t for t in t_off if t.kind == "produce"],
                  str([t.describe() for t in t_off]) + str(n_off))
            save_policy(store, 204001, min_count=0, max_count=1, auto_produce=True)
            t_dem, n_dem = plan_production(store, demand={204001: have_204 + 2},
                                           policies_map=facts_cap1,
                                           demand_cap=DEMAND_CAP_DEMAND)
            check("上限=1：火车口径临时无视上限，排到车厢需求 2 件",
                  [t.runs for t in t_dem if t.kind == "produce"] == [2],
                  str([t.runs for t in t_dem]) + str(n_dem))
            check("火车口径的说明写「车厢缺」而不是「订单缺」",
                  any("车厢缺" in line for line in n_dem), str(n_dem))
            try:
                plan_production(store, demand={204001: 2}, policies_map=facts_cap1,
                                demand_cap="demnad")
                bad_cap = "没报错"
            except ValueError as error:
                bad_cap = str(error)
            check("demand_cap 拼错直接报错（不静默退化成订单口径）",
                  "demand_cap" in bad_cap, bad_cap)
            save_policy(store, 204001, min_count=0, max_count=20, auto_produce=True)
            facts = policies(store)

            # ---- 三量：排产前先扣「正在生产量」，否则每轮重复排 ----
            class _Busy:
                """假工厂：队列里已有在产（`left_time>0`）—— 只验「排产前扣在产」。"""

                def __init__(self, item_id: int, growing: int = 2, capacity: int = 6) -> None:
                    self.id = 900
                    self.name = "糕点铺(自检)"
                    self.item_id = 105003
                    self.capacity = capacity
                    self.products = [{"product_id": 7000 + i, "item_id": item_id,
                                      "left_time": 60000 + i} for i in range(growing)]

                @property
                def ready(self) -> list:
                    return []

                @property
                def growing(self) -> list:
                    return list(self.products)

                @property
                def free_slots(self) -> int:
                    return max(0, self.capacity - len(self.products))

            have_204001 = int(stock(store).get(204001, 0))
            pend_204001 = 2
            tasks_busy, notes_busy = plan_production(
                store, demand={204001: have_204001 + pend_204001},
                policies_map=facts, factories=[_Busy(204001, pend_204001)])
            check("三量：需求 = 现有 + 在产 → 一件都不再排（不重复生产）",
                  not [t for t in tasks_busy if t.kind == "produce"], str(notes_busy))
            check("三量：pending() 返的是「份」不是「锅」（2 锅 × 每锅 1 = 2 份）",
                  int(pending(store, factories=[_Busy(204001, 2)]).get(204001, 0)) == 2,
                  str(pending(store, factories=[_Busy(204001, 2)])))

            tasks_more, _nm = plan_production(
                store, demand={204001: have_204001 + pend_204001 + 2},
                policies_map=facts, factories=[_Busy(204001, pend_204001)])
            more = [t for t in tasks_more if t.kind == "produce"]
            check("三量：只补真缺口（还差 2 个 → 排 2 锅，不是 4 锅）",
                  len(more) == 1 and more[0].runs == 2, str([t.runs for t in more]))

            # ---- 补货计划：低于下限补到上限 ----
            save_policy(store, 201001, min_count=0, max_count=60, auto_produce=False)
            save_policy(store, 201002, min_count=5, max_count=10, auto_produce=True)
            tasks3, notes3 = plan_production(store, policies_map=policies(store))
            plant = [t for t in tasks3 if t.kind == "plant" and t.item_id == 201002]
            check("低于下限 → 补种（2 块空地都种上）",
                  bool(plant) and len(plant[0].field_ids) == 2, str(notes3) + str(tasks3))
            check("补种计划带金币成本（玉米 plant_cost×块数）",
                  pl.crop_config(201002).get("plant_cost") is not None)

            # ---- 「上限 = 下限」不能整条跳过（2026-10-17 自动生产无效的真根因之一）----
            # 最常见的设完法就是上下限相等（「常备 10 个」），旧判据 `max <= min` 把它
            # 当「没配策略」整条 continue 掉 → 库存掉到 7 也不补，用户看到的就是「开了没反应」。
            save_policy(store, 201002, min_count=10, max_count=10, auto_produce=True)
            tasks_eq, notes_eq = plan_production(store, policies_map=policies(store))
            eq = [t for t in tasks_eq if t.kind == "plant" and t.item_id == 201002]
            check("上限=下限（常备 10 个）→ 低于下限照样补种，不再被静默跳过",
                  bool(eq), str(notes_eq))
            check("上限=下限时补到下限就停（补 to-min，不是补到上限 0）",
                  all(t for t in eq) and "玉米" in "".join(notes_eq), str(notes_eq)[:160])

            # ---- 在产量口径：left_time 不会自己走，不能拿它判「还在长」----
            t_now = 1793000000000
            check("在产口径：left_time 还是满值、但 plant_time 早过 → 不算在产（该收了）",
                  not field_still_growing({"plant_item_id": 201002, "left_time": 300000,
                                           "plant_time": t_now - 3_600_000}, now_ms=t_now))
            check("在产口径：刚种下 1 分钟 → 算在产",
                  field_still_growing({"plant_item_id": 201002, "left_time": 300000,
                                       "plant_time": t_now - 60_000}, now_ms=t_now))
            check("在产口径：没有 plant_time 才退回 left_time（>0 = 还在长）",
                  field_still_growing({"plant_item_id": 201002, "left_time": 300000},
                                      now_ms=t_now))

            # ---- 同一样东西只排一次（2026-10-17 实测：红糖被排了两条，第二条 20006）----
            _keys = [(t.kind, t.item_id, getattr(t, "factory_id", None)) for t in tasks3]
            check("排产计划里同一件东西只出现一次（同一块地不会被排两次）",
                  len(_keys) == len(set(_keys)), str(_keys))
            _t1 = Task(kind="plant", item_id=201002, runs=1, field_ids=(11, 12))
            _t2 = Task(kind="plant", item_id=201002, runs=1, field_ids=(12, 13))
            _t3 = Task(kind="plant", item_id=201004, runs=1, field_ids=(11,))
            _mt = [_t1, _t2, _t3]
            _merge_tasks(_mt)
            check("合并兜底：同物品两条任务合成一条，地块去重、锅数相加",
                  len(_mt) == 2 and _mt[0].runs == 2
                  and tuple(_mt[0].field_ids) == (11, 12, 13),
                  str([(t.item_id, t.runs, t.field_ids) for t in _mt]))

            # ---- 出售计划 ----
            save_policy(store, 201001, min_count=0, max_count=10, auto_sell=True)
            sales, notes4 = plan_sales(store, policies_map=policies(store))
            check("高于上限才卖：20-10=10", bool(sales) and sales[0].count == 10, str(notes4))
            check("没开自动出售的不卖", all(t.item_id == 201001 for t in sales), str(sales))

            # ---- 出售签名自洽 ----
            batch = plan_sale_batch(201001, 10, token="test-token", fv="3091", ts=1792210000000)
            check("出售请求：参数只有 item_id + count",
                  batch.params == {"item_id": 201001, "count": 10}, str(batch.params))
            check("出售请求：签名 32 位十六进制", len(batch.body.rsplit("sig=", 1)[-1]) == 32,
                  batch.body[-40:])
            verify_sale_batch(batch, token="test-token", fv="3091")
            check("出售请求：body 与签名自洽（不抛异常）", True)

            # ---- 出售回写 ----
            sale_doc = {"result": 1, "messages": [
                {"msg_type": 102, "warehouses": [{"category": 1, "items_cost": [
                    {"item_id": 201001, "count": 10}]}]},
                {"msg_type": 103, "gold_inc": 120}]}
            applied = apply_sale(store, sale_doc, task=SaleTask(201001, 10, 1), request_ts=1)
            check("出售回写：扣库存 20→10", stock(store).get(201001) == 10, str(stock(store)))
            check("出售回写：金币 500→620", _scalar(store, "gold_coin") == 620,
                  str(_scalar(store, "gold_coin")))
            again = apply_sale(store, sale_doc, task=SaleTask(201001, 10, 1), request_ts=1)
            check("出售回写幂等：同一 ts 不重复扣", stock(store).get(201001) == 10
                  and _scalar(store, "gold_coin") == 620, str(stock(store)))
            check("出售流水入表", len(store.sale_log()) == 1, str(store.sale_log()))

            # ---- dry-run 不发包 ----
            tasks4 = [Task(kind="produce", item_id=204001, runs=1, factory_id=900, expect_ms=180000)]
            report = run_tasks(store, tasks4, send=False, token="test-token", fv="3091")
            check("dry-run：算请求但不发（sent=0）", report.sent == 0 and report.done,
                  report.summary())
            report2 = sell_items(store, [SaleTask(201001, 5, 1)], send=False,
                                 token="test-token", fv="3091")
            check("出售 dry-run：算请求但不发（sent=0）", report2.sent == 0 and report2.done,
                  report2.summary())

            # ---- 「能生产就生产」：不看逐物品、按耗时最短、软顶、缺原料补种 ----
            store.save_snapshot({"result": 1, "messages": [
                {"msg_type": 2, "gold_coin": 5000, "level": 20,
                 "crops_capacity": 75, "goods_capacity": 75},
                {"msg_type": 3, "warehouses": [
                    {"category": 1, "items": [{"item_id": 201001, "count": 20},
                                              {"item_id": 201002, "count": 5}]},
                    {"category": 2, "items": [{"item_id": 202001, "count": 5},
                                              {"item_id": 204012, "count": 5},
                                              {"item_id": 201010, "count": 5},
                                              {"item_id": 201009, "count": 5},
                                              {"item_id": 207001, "count": 5},
                                              {"item_id": 207002, "count": 5}]}]},
                {"msg_type": 4, "fields": [
                    {"id": 11, "x": 1, "y": 1, "plant_item_id": -1, "plant_time": -1},
                    {"id": 12, "x": 2, "y": 1, "plant_item_id": -1, "plant_time": -1}]},
                {"msg_type": 6, "factories": [
                    {"id": 950, "item_id": 105003, "capacity": 6, "products": []}]},
            ]}, {"taken_ms": int(time.time() * 1000)}, source="selftest", kind="selftest")

            # 补货不看 `auto_produce`，但**看上下限**（2026-10-19 起：没设就不补）。
            # 这里给面包设上限 3、自动生产关 —— 照样该排。
            save_policy(store, 204001, min_count=1, max_count=3, auto_produce=False)
            tasks5, notes5 = plan_fill(store, cap=3)
            runs = [(t.item_id, int(t.runs or 0)) for t in tasks5 if t.kind == "produce"]
            check("能生产就生产：设了上限、自动生产关，照样排面包",
                  any(iid == 204001 for iid, _ in runs), f"{runs}{notes5}")
            # 三明治 204006 要 Lv33，这份快照是 Lv20 —— 它**不该**出现在计划里（20086 防线）。
            # 所以「按耗时最短」在这里比的是面包 300s vs 玉米松饼 1800s。
            check("按耗时最短：300s 的面包排在 1800s 的玉米松饼前面",
                  [iid for iid, _ in runs][:2] == [204001, 204002], str(runs))
            check("未解锁的产物不进计划（三明治需 Lv33，当前 Lv20）",
                  all(iid != 204006 for iid, _ in runs), str(runs))
            check("软顶：每种产物最多 cap=3 锅", bool(runs) and all(r <= 3 for _, r in runs),
                  str(runs))
            check("空位用完就停：6 格 → 本批总锅数不超过 6",
                  sum(r for _, r in runs) <= 6, str(runs))

            # 小麦清零 → 面包/三明治都排不出来，应该转去补种小麦（有空地就行）
            # 补种同样「设了才补」：给小麦一条上限 20 的策略
            save_policy(store, 201001, min_count=0, max_count=20, auto_produce=False)
            store.update_row("farm_warehouse_item", {"category": 1, "item_id": 201001},
                             {"count": 0}, endpoint="selftest", status="applied",
                             note="自检：清空小麦，验「缺原料就补种」")
            tasks6, notes6 = plan_fill(store, cap=3)
            plants = [t for t in tasks6 if t.kind == "plant"]
            check("缺原料 → 补种对应作物（小麦）",
                  any(t.item_id == 201001 for t in plants),
                  f"{[t.describe() for t in tasks6]}{notes6}")
            check("补种只占现有空地（2 块），不硬凑",
                  all(len(t.field_ids) <= 2 for t in plants),
                  str([t.field_ids for t in plants]))

            # ---- 工厂排满 / 排不出时，作物照样补种（2026-10-19 用户实测的缺口）----
            # 以前补种只挂在「排产发现缺原料」上：工厂一满就没有 shortage，
            # 作物一路耗到 0、几十块空地空着也不种。这里直接用空 ctx 造场景，
            # 不依赖上面那套库（那些库的工厂状态一直在变）。
            _two = [{"id": 41, "x": 1, "y": 1, "plant_item_id": -1, "plant_time": -1},
                    {"id": 42, "x": 2, "y": 1, "plant_item_id": -1, "plant_time": -1}]
            # 补种也要「设了才补」：给每个能种的作物各配一条上限 20 的策略
            # （2026-10-19 新口径：没设上下限的作物补货通道不碰）
            _crop_pol = {}
            for _info in pl.suggest_crops(70, 100_000, limit=0):
                _cid = num(_info.get("item_id"))
                if _cid is not None:
                    _crop_pol[int(_cid)] = Policy(int(_cid), category=1,
                                                  min_count=10, max_count=20)
            ctx_full = _PlanCtx(stock_now={}, policies_map=_crop_pol, factories=[],
                                fields=list(_two), wallet=100_000, level=70)
            ctx_full.allow_plant = True
            _fill_crops(ctx_full, 20, room_crops=100)
            plants_full = [t for t in ctx_full.tasks if t.kind == "plant"]
            check("没有工厂可排时也补种（不再等「缺原料」才种）",
                  bool(plants_full), str([t.describe() for t in ctx_full.tasks]))
            check("补种按生长时间升序（最短的先种，仓里回血最快）",
                  [product_time_ms(t.item_id) or 0 for t in plants_full]
                  == sorted(product_time_ms(t.item_id) or 0 for t in plants_full),
                  str([(t.item_id, product_time_ms(t.item_id)) for t in plants_full]))
            check("补种不超过空地数",
                  sum(len(t.field_ids) for t in plants_full) <= len(_two),
                  str([t.field_ids for t in plants_full]))
            check("补种说明写清「库存 + 在产 → 目标」",
                  any("→ 目标 20" in str(n) for n in ctx_full.notes), str(ctx_full.notes))

            # ---- 补货目标 = 逐物品 `max_count`（2026-10-19「重复种小麦 / 一直做面包」）----
            # 老口径：补货一律按全局软顶 20 补，出售按逐物品上限卖 → 补到 20、卖回 11、
            # 下一拍再补种，日志里每分钟一对 plant + sale。目标必须与出售同一个上界。
            check("fill_target：有策略就按它的 max_count（小麦上限 11 → 目标 11）",
                  fill_target(201001, 20, {201001: Policy(201001, min_count=10, max_count=11)}) == 11,
                  str(fill_target(201001, 20, {201001: Policy(201001, min_count=10, max_count=11)})))
            # 2026-10-19 用户：「如果没设置上限就补到下限，不要补到软顶」
            check("fill_target：只设下限（胡萝卜 15/0）→ 补到下限 15，不补到软顶 20",
                  fill_target(201005, 20, {201005: Policy(201005, min_count=15, max_count=0)}) == 15,
                  str(fill_target(201005, 20, {201005: Policy(201005, min_count=15, max_count=0)})))
            check("fill_target：上下限都没设（0/0）→ 0（不补，不再按软顶硬补）",
                  fill_target(201001, 20, {201001: Policy(201001, min_count=0, max_count=0)}) == 0)
            check("fill_target：没有策略行 → 0（没设过就不补）",
                  fill_target(201001, 20, {}) == 0)
            check("fill_target：策略上限高于软顶（种子默认 40）→ 仍按软顶 20，不放大补货",
                  fill_target(201001, 20, {201001: Policy(201001, min_count=5, max_count=40)}) == 20)
            check("fill_target：只设下限且高于软顶（30）→ 仍按软顶 20 封顶",
                  fill_target(201001, 20, {201001: Policy(201001, min_count=30, max_count=0)}) == 20)

            # 端到端：只设下限的作物补到下限就停；没设上下限的作物一块都不种
            _carrot_only = {201005: Policy(201005, category=1, min_count=15, max_count=0)}
            ctx_floor = _PlanCtx(stock_now={}, policies_map=_carrot_only, factories=[],
                                 fields=list(_two), wallet=100_000, level=70)
            ctx_floor.allow_plant = True
            _fill_crops(ctx_floor, 20, room_crops=100)
            _carrot_tasks = [t for t in ctx_floor.tasks if int(t.item_id) == 201005]
            _carrot_units = sum(len(t.field_ids or []) * max(1, product_quantity(201005))
                                for t in _carrot_tasks)
            check("只设下限 15 → 胡萝卜只补到 15 份（不会因为没填上限就补到 20）",
                  bool(_carrot_tasks) and _carrot_units <= 15,
                  f"{_carrot_units} 份 / {[t.describe() for t in _carrot_tasks]}")
            check("没设上下限的作物一件都不补（清单里只有胡萝卜）",
                  all(int(t.item_id) == 201005 for t in ctx_floor.tasks),
                  str([t.describe() for t in ctx_floor.tasks]))

            ctx_max = _PlanCtx(stock_now={201001: 11},
                               policies_map={201001: Policy(201001, min_count=10, max_count=11)},
                               factories=[], fields=list(_two), wallet=100_000, level=70)
            ctx_max.allow_plant = True
            _fill_crops(ctx_max, 20, room_crops=100)
            check("库存已到逐物品上限（11）→ 不再补种小麦（否则会被自动出售卖回去，来回死循环）",
                  all(t.item_id != 201001 for t in ctx_max.tasks),
                  str([t.describe() for t in ctx_max.tasks]))

            # 缺料也要扣在产：地里已有 8 株在长的小麦，2 锅面包只要 6 株 → 不该再种
            ctx_pending = _PlanCtx(stock_now={}, policies_map={}, factories=[], fields=[],
                                   wallet=100_000, level=70, pending_now={201001: 8})
            check("缺料计算扣在产：地里已有 8 株小麦，2 锅面包（6 株）不算缺 → 不重复补种",
                  _material_shortage(ctx_pending, 204001, 2) == {},
                  str(_material_shortage(ctx_pending, 204001, 2)))

            # 所有作物都到软顶 → 一块也不种（空地留着，不是见地就种）
            _all_crops = {int(i["item_id"]): 20 for i in pl.suggest_crops(None, None, limit=0)}
            ctx_cap = _PlanCtx(stock_now=_all_crops, policies_map={}, factories=[],
                               fields=list(_two), wallet=100_000, level=70)
            ctx_cap.allow_plant = True
            _fill_crops(ctx_cap, 20, room_crops=100)
            check("作物都到软顶 → 一块也不种（不为了填地而种）",
                  not ctx_cap.tasks, str([t.describe() for t in ctx_cap.tasks]))

            # 作物仓没空间 → 不种（种了收不进来）
            ctx_room = _PlanCtx(stock_now={}, policies_map={}, factories=[],
                                fields=list(_two), wallet=100_000, level=70)
            ctx_room.allow_plant = True
            _fill_crops(ctx_room, 20, room_crops=0)
            check("作物仓没空间 → 不种（收了放不进去）",
                  not ctx_room.tasks, str([t.describe() for t in ctx_room.tasks]))

            # 货仓塞满 → 工厂货不排（排了也收不进去，白烧原料）
            store.update_row("farm_warehouse_item", {"category": 1, "item_id": 201001},
                             {"count": 20}, endpoint="selftest", status="applied",
                             note="自检：小麦补回来，排除「缺原料」这个干扰")
            store.update_row("farm_warehouse_item", {"category": 2, "item_id": 201010},
                             {"count": 200}, endpoint="selftest", status="applied",
                             note="自检：把货仓塞爆（200 > 75），验排产会让路")
            tasks7, notes7 = plan_fill(store, cap=3)
            check("仓库满了就不排工厂货（收了也放不进去）",
                  not [t for t in tasks7 if t.kind == "produce"],
                  str([t.describe() for t in tasks7]))
            check("仓库满时把原因说明白", any("已满" in str(n) for n in notes7), str(notes7))

            # ---- 2026-11-19：仓库「快满」（≥95%）→ 这一轮不再往里排产 ----
            store.update_row("farm_warehouse_item", {"category": 2, "item_id": 201010},
                             {"count": 72}, endpoint="selftest", status="applied",
                             note="自检：货仓 72/75（96%）＝快满，验「先卖/先交订单」这道闸")
            tasks_near, notes_near = plan_fill(store, cap=3)
            check("仓库快满（72/75）→ 不再往里排产，并说清「先卖超上限的或先交订单」",
                  not [t for t in tasks_near if t.kind == "produce"]
                  and any("快满" in str(n) and "先" in str(n) for n in notes_near),
                  str([t.describe() for t in tasks_near]) + str(notes_near[:2]))

            # ---- 2026-11-19：订单缺口进补货（"订单交得慢" 的另一半原因）----
            # 口径：只算「还没交、还能交」的单；缺口 = 需求 − 现有
            store.update_row("farm_warehouse_item", {"category": 2, "item_id": 201010},
                             {"count": 1}, endpoint="selftest", status="applied",
                             note="自检：货仓恢复，别让「快满」挡住订单缺口这条")
            have_204 = int(stock(store).get(204001, 0))
            store.sync_order_board([
                {"order_id": 9101, "slot": 1, "coin": 10, "exp": 1, "status": 0,
                 "items": [{"item_id": 204001, "count": have_204 + 5}]},
                {"order_id": 9102, "slot": 2, "coin": 10, "exp": 1, "status": 1,
                 "items": [{"item_id": 204001, "count": 999}]},        # 已完成 → 不算需求
                {"order_id": 9103, "slot": 3, "coin": 10, "exp": 1, "status": 0,
                 "items": [{"item_id": 204001, "count": 888}]},        # 已提交 → 不算需求
            ], at_ms=int(time.time() * 1000), source="selftest")
            # 「已提交」是**本地标记**（服务端不下发，`sync_order_board` 也故意不从入参读它），
            # 所以要用 `mark_order` 打上，才验证得到「已提交的不算需求」。
            store.mark_order(9103, submitted=1, submit_ms=int(time.time() * 1000))
            gaps_now = order_gaps(store)
            check("order_gaps：只算还没交的单（已完成 / 已提交都不算需求）",
                  gaps_now.get(204001) == 5, str(gaps_now))
            check("order_gaps：缺口 = 需求 − 现有（不是需求本身）",
                  gaps_now.get(204001) == have_204 + 5 - have_204, str(gaps_now))
            # 这件货「没设上下限」（fill_target=0）→ 老口径一件都不排；现在按订单缺口排
            save_policy(store, 204001, min_count=0, max_count=0, auto_produce=True)
            tasks_gap, notes_gap = plan_fill(store, cap=3)
            check("补货：订单缺的货**即使没设上下限也排产**，并且排在第一位",
                  bool([t for t in tasks_gap if t.kind == "produce" and t.item_id == 204001]),
                  str([t.describe() for t in tasks_gap]) + str(notes_gap[:2]))
            check("补货：说明里点名「订单缺口优先」", any("订单缺口" in str(n) for n in notes_gap),
                  str(notes_gap[:3]))
            store.sync_order_board([], at_ms=int(time.time() * 1000), source="selftest")

            # ---- 快照旧 → 只排工厂、不补种；等级不够的作物不种（20006 / 20086 的本地防线）----
            store.update_row("farm_warehouse_item", {"category": 2, "item_id": 201010},
                             {"count": 5}, endpoint="selftest", status="applied",
                             note="自检：货仓恢复，别让「已满」盖住「缺原料」这条")
            store.update_row("farm_warehouse_item", {"category": 1, "item_id": 201001},
                             {"count": 0}, endpoint="selftest", status="applied",
                             note="自检：小麦清零，制造「缺原料该补种」")
            tasks8, notes8 = plan_fill(store, cap=3, allow_plant=False)
            check("快照旧（allow_plant=False）→ 一条补种都不排",
                  not [t for t in tasks8 if t.kind == "plant"],
                  str([t.describe() for t in tasks8]))
            check("快照旧时说明「只排工厂、不补种」",
                  any("不补种" in str(n) for n in notes8), str(notes8))

            _lock = num(pl.crop_config(201013).get("level_unlock")) or 2
            _ctx_lv = _PlanCtx(stock_now={}, policies_map={}, factories=[],
                               fields=[{"id": 21, "plant_item_id": -1}], wallet=1000,
                               level=int(_lock) - 1)
            check("等级不够的作物不补种（否则服务端回 20086「无法操作未解锁事物」）",
                  _plan_crops(_ctx_lv, 201013, 5) == 0 and not _ctx_lv.tasks,
                  str(_ctx_lv.notes))
            _ctx_lv.level = int(_lock)
            check("等级够了就照种（上一条不是把作物全拦了）",
                  _plan_crops(_ctx_lv, 201013, 5) > 0, str(_ctx_lv.notes))

            # 工厂产物守同一条线：等级不够的**不排**。
            # 真库实测（2026-10-19 11:05）：Lv70 的号每轮都排「芒果千层 204119」（需 Lv73），
            # 服务端回 20086，白烧一条请求，还把这轮剩下的任务（含补种）带停了。
            # 这里只把「解锁等级」的来源临时改成 999（判断逻辑跑的是真代码）。
            _real_unlock = globals()["unlock_level"]
            globals()["unlock_level"] = lambda item_id: 999
            try:
                tasks_fx, notes_fx = plan_fill(store, cap=5)
            finally:
                globals()["unlock_level"] = _real_unlock
            check("等级不够的工厂产物不排（20086 的本地防线）",
                  not [t for t in tasks_fx if t.kind == "produce"],
                  str([t.describe() for t in tasks_fx]))
            check("跳过未解锁产物时把「需 LvX」写清楚",
                  any("跳过" in str(n) and "Lv" in str(n) for n in notes_fx), str(notes_fx))
            _fx_tasks, _fx_notes = plan_fill(store, cap=5)
            check("解锁等级恢复正常后工厂产物照排（上一条不是把排产全拦了）",
                  bool([t for t in _fx_tasks if t.kind == "produce"]),
                  f"{[t.describe() for t in _fx_tasks]}{_fx_notes}")

            # ---- 饲料厂不归「能生产就生产」（2026-10-19 搬到养殖页）----
            # 真库上饲料厂在 5 座厂里排第 1；以前 plan_fill 会按整链耗时给它排饲料，
            # 与养殖通道的「缺几份排几锅」各排一次 → 槽位/原料吃双份。这里造一份
            # 「只有饲料厂 + 原料充足」的快照：补货必须一条饲料任务都不出。
            store.save_snapshot({"result": 1, "messages": [
                {"msg_type": 2, "gold_coin": 5000, "level": 99,
                 "crops_capacity": 75, "goods_capacity": 75},
                {"msg_type": 3, "warehouses": [
                    {"category": 1, "items": [
                        {"item_id": 201001, "count": 99},      # 小麦
                        {"item_id": 201002, "count": 99}]},    # 玉米
                    {"category": 2, "items": []}]},
                {"msg_type": 4, "fields": []},
                {"msg_type": 6, "factories": [
                    {"id": 777, "item_id": FEED_FACTORY_ITEM, "capacity": 2, "products": []}]},
            ]})
            feed_tasks, feed_notes = plan_fill(store, cap=20, allow_plant=False)
            feed_ids_done = {203001, 203002, 203003, 203004, 203005}
            check("补货不排饲料厂（饲料缺多少归养殖页「自动喂养」）",
                  not [t for t in feed_tasks
                       if int(getattr(t, "item_id", 0) or 0) in feed_ids_done],
                  str([t.describe() for t in feed_tasks]))
            check("说明里点名「饲料厂不在补货范围」，不让人以为漏了一座厂",
                  any("饲料厂" in str(n) for n in feed_notes), str(feed_notes))

            # 订单那条路（plan_production）也要守同一条线：快照旧就别种地
            _ord_tasks, _ord_notes = plan_production(
                store, demand={201002: 30}, policies_map=policies(store), allow_plant=False)
            check("快照旧时订单缺货也不补种（只排工厂）",
                  not [t for t in _ord_tasks if t.kind == "plant"],
                  f"{[t.describe() for t in _ord_tasks]}{_ord_notes}")

            # ---- 「工厂满了」必须点名到具体工厂，而不是给一个加起来的总数 ----
            # 真库实测（2026-10-18 12:31）：5 座厂里 4 座 2/2 满、乳品厂空着 2 格，
            # 旧文案却是「工厂满了（8/10 格）」—— 10 格只用 8 格，看着像还有空位。
            store.save_snapshot({"result": 1, "messages": [
                {"msg_type": 2, "gold_coin": 5000, "level": 20,
                 "crops_capacity": 75, "goods_capacity": 75},
                {"msg_type": 3, "warehouses": [
                    {"category": 1, "items": []}, {"category": 2, "items": []}]},
                {"msg_type": 4, "fields": []},
                {"msg_type": 6, "factories": [
                    {"id": 951, "item_id": 105003, "capacity": 2, "products": [
                        {"item_id": 204001, "left_time": 1000, "start_time": 1},
                        {"item_id": 204001, "left_time": 1000, "start_time": 1}]},
                    {"id": 952, "item_id": 105001, "capacity": 2, "products": []}]},
            ]}, {"taken_ms": int(time.time() * 1000)}, source="selftest", kind="selftest")
            tasks9, notes9 = plan_fill(store, cap=3)
            joined = " ".join(str(n) for n in notes9)
            check("工厂满了要点名到那座厂（不给「所有厂加起来 8/10」这种假总数）",
                  not tasks9 and "2/2 格" in joined and "105003" in joined, joined)
            check("没满的厂不会被算进「满了」", "105001" not in joined, joined)

    # ---- 两种「做不了」必须分开说（2026-10-18 真事故）----
    # 订单缺牛奶时原先只报「没有能生产的工厂（配方建筑未建）」，看起来像配置缺了，
    # 实际上该去动物栏收产物；而鸡蛋布丁那种是真的没建那座厂（105007 街头小吃）。
    check("养殖产物认得出（牛奶 202002 → 奶牛）", _animal_owner(202002) == "奶牛",
          _animal_owner(202002))
    check("工厂货不会被认成养殖产物", _animal_owner(204001) == "", _animal_owner(204001))
    check("未建的工厂点名到建筑（鸡蛋布丁 204022 → 105007 街头小吃）",
          _maker_building(204022) == (105007, "街头小吃"), str(_maker_building(204022)))
    check("已建的工厂也认得出（面包 204001 → 105003）",
          _maker_building(204001)[0] == 105003, str(_maker_building(204001)))

    # ---- 来源口径（2026-10-18 用户：鸡蛋/牛奶等补货在养殖，农作物才是种植）----
    check("来源：小麦 201001 = 种植", item_source(201001) == (SOURCE_CROP, ""),
          str(item_source(201001)))
    check("来源：牛奶 202002 = 养殖（奶牛）", item_source(202002) == (SOURCE_ANIMAL, "奶牛"),
          str(item_source(202002)))
    check("来源：面包 204001 = 工厂（糕点铺）",
          item_source(204001) == (SOURCE_FACTORY, "糕点铺"), str(item_source(204001)))
    check("来源：奶油 204010 是工厂货（别把乳品厂成品当成养殖产物）",
          item_source(204010)[0] == SOURCE_FACTORY, str(item_source(204010)))
    check("来源标签：养殖产物带产出者", source_label(202002) == "养殖（奶牛 产出）",
          source_label(202002))
    check("来源标签：作物只写「种植」", source_label(201001) == "种植", source_label(201001))

    # ---- 果园产物（2026-10-31 用户：苹果 205001… 显示成「农田通道收」是错的）----
    # 它们进谷仓（category=1），但产地是果树 / 花丛，走 fruit/harvest。
    _orchard_items = {205001: "苹果树", 205002: "玫瑰花丛", 205003: "蜜桃树",
                      205004: "柠檬树", 205005: "可可树", 205006: "茶叶丛",
                      205007: "甜橙树", 205008: "芒果树"}
    _wrong = {iid: item_source(iid) for iid, owner in _orchard_items.items()
              if item_source(iid) != (SOURCE_TREE, owner)}
    check("来源：苹果 205001 … 芒果 205008 全部 = 果园（各自的树 / 丛）",
          not _wrong, str(_wrong))
    check("来源标签：果树产物写「果园（苹果树 产出）」而不是「种植」",
          source_label(205001) == "果园（苹果树 产出）" and is_tree_product(205001),
          source_label(205001))
    check("果园产物的通道是「果园通道」，不是「农田通道」",
          SOURCE_LANE[SOURCE_TREE] == "果园通道"
          and SOURCE_LANE[item_source(205001)[0]] != "农田通道", str(SOURCE_LANE))
    check("果树产物不会被排成种地任务（crops/plant 只认地块作物）",
          _plan_item(_PlanCtx(stock_now={}, policies_map={}, factories=[], fields=[],
                              wallet=None), 205001, 5) == 0, "")
    check("果树产物估时不会因为「农田没空地」被当成估不出（否则订单会被误删）",
          estimate_ms(205001, 3, stock_now={}, policies_map={}, factories=[], fields=[],
                      field_total=0) is not None
          and estimate_ms(201001, 3, stock_now={}, policies_map={}, factories=[], fields=[],
                          field_total=0) is None,
          "201001 没地块时确实估不出；205001 不该走这条路")

    # ---- 同一件养殖产物被多单要时只提示一次（原先 6 单要牛奶就刷 6 行）----
    _ctx_dup = _PlanCtx(stock_now={}, policies_map={}, factories=[], fields=[], wallet=None)
    _plan_item(_ctx_dup, 202002, 5)
    _plan_item(_ctx_dup, 202002, 3)
    check("同一件养殖产物只提示一次（不刷复读机）",
          sum("养殖产物" in n for n in _ctx_dup.notes) == 1, str(_ctx_dup.notes))

    with tempfile.TemporaryDirectory() as _tmp2, \
            lover_db.Store(Path(_tmp2) / "source.sqlite3") as store:
        # 只有乳品厂、仓里 0 牛奶 → 奶油的原料缺口全在养殖产物上
        store.save_snapshot({"result": 1, "messages": [
            {"msg_type": 2, "gold_coin": 5000, "level": 20,
             "crops_capacity": 75, "goods_capacity": 75},
            {"msg_type": 3, "warehouses": [{"category": 1, "items": []},
                                           {"category": 2, "items": []}]},
            {"msg_type": 4, "fields": []},
            {"msg_type": 6, "factories": [
                {"id": 953, "item_id": 105004, "capacity": 2, "products": []}]},
        ]}, {"taken_ms": int(time.time() * 1000)}, source="selftest", kind="selftest")
        tasks10, notes10 = plan_fill(store, cap=3)
        joined10 = " ".join(str(n) for n in notes10)
        check("没设上下限的产物不自动补（奶油 204010 没有策略行 → 一条都不排，"
              "并说明「没设上下限」）",
              all(int(t.item_id) != 204010 for t in tasks10) and "没设上下限" in joined10,
              f"{[t.describe() for t in tasks10]}{notes10}")
        # 给它设上下限后才会进补货计划（下面才是「缺料归谁」的验证）
        save_policy(store, 204010, min_count=1, max_count=3, auto_produce=False)
        tasks10, notes10 = plan_fill(store, cap=3)
        joined10 = " ".join(str(n) for n in notes10)
        check("补货缺养殖产物时点名归养殖通道（不再是「不是作物，补货通道不管它」）",
              "养殖产物" in joined10 and "归养殖通道" in joined10
              and "不是作物" not in joined10, joined10)
        check("补货不会把养殖产物排进任务（202002 只能等动物收）",
              all(int(t.item_id) != 202002 for t in tasks10), str(tasks10))

    print(f"\n{total - failed}/{total} 项通过")
    return 0 if failed == 0 else 1


def _scalar(store, key: str):
    try:
        for segment in (store.scalars() or {}).values():
            if key in (segment or {}):
                return segment[key]
    except Exception:  # noqa: BLE001
        return None
    return None


def _raises(fn) -> bool:
    try:
        fn()
    except (ValueError, SystemExit):
        return True
    return False


# ---------------------------------------------------------------------------
# 六、按分类表「铺一遍监控」（2026-10-29）
# ---------------------------------------------------------------------------

#: 用户分类表里出现过的分区（文件里没有「其它」这一段：工具 / 票券不设库存监控）
MONITORED_GROUPS: tuple[str, ...] = ("crops", "orchard", "apiary", "animals",
                                     "factory", "fishery")


def plan_monitor_unhide(store) -> list[int]:
    """按分类表该出现在监控里的东西，现在被「移出监控」的有哪些 → 列表。

    **为什么要有这一步**：用户 2026-10-29 给的分类表把这些物品按页面分了段，
    但其中 5 种饲料 / 3 种矿锭 / 1 种糕点以前被「移出监控」过（当时的清单是 200 行全集，
    移出是为了少滚屏）。分段之后它们各自有归属页，就该回到清单里 —— 否则那一页
    「只显示饲料 + 产物」却少一半，看着像坏了。

    只恢复**文件里有的段**（`MONITORED_GROUPS`）；工具 / 建材 / 票券（`other`）不动，
    那些本来就不该有库存上下限。
    """
    if store is None:
        return []
    hidden = hidden_items(store)
    out: list[int] = []
    for item_id in sorted(hidden):
        if monitor_group(item_id) in MONITORED_GROUPS:
            out.append(int(item_id))
    return out


def apply_monitor_unhide(store, *, note: str = "按分类表恢复监控") -> list[int]:
    """把 `plan_monitor_unhide` 列出的那些「加回监控」→ 实际加回的 id 列表。"""
    targets = plan_monitor_unhide(store)
    for item_id in targets:
        unhide_item(store, item_id)        # 内部会落 `meta['warehouse.hidden']`
    return targets


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="仓库库存策略 + 订单自动规则（自检/查看）")
    parser.add_argument("--selftest", action="store_true", help="跑自检")
    parser.add_argument("--db", default="", help="数据库路径（默认 data/lover.sqlite3）")
    parser.add_argument("--policy", action="store_true", help="打印当前策略")
    parser.add_argument("--rules", action="store_true", help="打印订单规则")
    parser.add_argument("--monitor-plan", action="store_true",
                        help="按分类表看「哪些可生产的物品被移出监控了」（只读）")
    parser.add_argument("--monitor-apply", action="store_true",
                        help="把它们加回监控（本地配置，不发包）")
    parser.add_argument("--monitor-groups", action="store_true",
                        help="打印每个分区归哪个页面、各有多少件")
    args = parser.parse_args()
    if args.selftest:
        return selftest()

    import lover_db
    path = Path(args.db) if args.db else lover_db.DEFAULT_DB
    with lover_db.Store(path) as store:
        if args.monitor_groups:
            for page_id, groups in MONITOR_PAGE_SCOPES.items():
                for group in groups:
                    ids = [i for i in (catalog_items(1) + catalog_items(2))
                           if monitor_group(i) == group]
                    print(f"  {page_id:<8} {MONITOR_GROUPS[group]:<22} "
                          f"{len(ids)} 件")
            return 0
        if args.monitor_plan or args.monitor_apply:
            targets = plan_monitor_unhide(store)
            if not targets:
                print("✓ 分类表里的物品都在监控里（没有被移出的）")
                return 0
            print(f"{'将' if args.monitor_plan else '已'}恢复 {len(targets)} 件：")
            for item_id in targets:
                print(f"  {item_id} {label_of(item_id):<14} "
                      f"→ {MONITOR_GROUPS[monitor_group(item_id)]}")
            if args.monitor_apply:
                apply_monitor_unhide(store)
                print("已写回 meta['warehouse.hidden']（想撤销就点那一页的「移出监控」）")
            return 0
        if args.rules or not args.policy:
            data = rules(store)
            print(f"订单规则：最长 {data['max_hours']:g} 小时 ｜ 零库存删单 "
                  f"{'开' if data['delete_zero'] else '关'} ｜ 名单 "
                  f"{'、'.join(label_of(x) for x in data['blacklist']) or '（空）'}")
        if args.policy or not args.rules:
            stock_now = stock(store)
            caps = capacity(store)
            for category in (1, 2):
                print(f"\n{CATEGORY_LABELS.get(category, category)} "
                      f"容量 {caps.get(category, '—')}")
                for item_id, policy in sorted(policies(store, category=category).items()):
                    print(f"  {label_of(item_id):<10} 现有 {stock_now.get(item_id, 0):>3} ｜ "
                          f"{policy.min_count}~{policy.max_count} ｜ "
                          f"生产 {'开' if policy.auto_produce else '关'} ｜ "
                          f"出售 {'开' if policy.auto_sell else '关'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
