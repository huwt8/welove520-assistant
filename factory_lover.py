#!/usr/bin/env python3
"""恋人空间 · 工厂收获/生产/取消 —— `POST /v1/game/farm/factory/harvest|produce|producecancel`。

报文取证（2026-10-16，Reqable #21019 / #21033 / #21060，与 harvest/plant 两脚本同一套纪律）
----------------------------------------------------------------------------------
收获（一条请求收一个工厂的若干个完工产品）::

    factory_id=9461375506&product_ids=15816360912&rainbow_coin=0&
    rainbow_discount_item=undefined&access_token=…&fv=3091&ts=…&sig=…

    * `product_ids` 逗号拼接（同工厂的多个一起收）；
    * `rainbow_discount_item=undefined` 是客户端**原样发出**的字面量 —— 照抄，
      签名也把它算进去（服务端验收过的就是这串字节）。

生产（一条请求给一个工厂排一个产品）::

    factory_id=9461375506&item_id=204014&access_token=…&fv=3091&ts=…&sig=…

收获响应（result==1）::

    103 = BASIC_INFO(exp_inc)                      经验 +4（=配置表 204014.exp）
    102 = WAREHOUSE_CHANGE(category=2, items_inc)  产物入库（category 2 = 工厂产物仓）
    10  = FACTORY_HARVEST(product_ids)             产品**出队**（products[] 里删掉）

生产响应（result==1）::

    9   = FACTORY_PRODUCE(products:[{left_time, product_id, produce_start_time, …}])
                                                    产品**入队**（left_time 倒计时）
    102 = WAREHOUSE_CHANGE(items_cost)             扣原料（category 1，红糖=甘蔗×1）

取消生产（一条请求取消一个 product；#21060）::

    factory_id=9362689916&product_id=15816526452&item_id=204001
    &access_token=…&fv=3091&ts=…&sig=…
    * `item_id` 是**被取消产品自身**的 item_id（如 204001 面包），不是原料。

取消响应（result==1）::

    470 = FACTORY_CANCEL_PRODUCE                   官方常量（bundle）；
                                                    ⚠ `product_id=0`、`products=[]` ——
                                                    **不回显被取消的是哪锅**，客户端靠
                                                    自己的请求知道，所以回写时必须把
                                                    请求里的 product_id 传进来。
    102 = WAREHOUSE_CHANGE(category=1, items_inc)  **原料按配置表原数退还**
                                                    （面包=小麦 201001×3）；
                                                    进度作废、经验不给。

数据模型（本地库）::

    farm_factory           id / item_id(105001~105006) / capacity（队列槽位）
    farm_factory_product   product_id / factory_id / item_id(204xxx) / left_time /
                           produce_start_time；`left_time <= 0`（实际是 -1）= 已完工待收

配置表（catalog）::

    产品 204014 红糖: material=[{id:201004,count:1}]  time_produce=1200s  exp=4
    工厂 105005 制糖厂: product=[204014,204015,204016]  capacity_min=2

用法
----
    python factory_lover.py --list                    # 只读：各工厂队列与可收/可排产
    python factory_lover.py --refresh --list          # 先取最新快照再看
    python factory_lover.py --send --all-ready        # 收掉所有工厂的完工产品
    python factory_lover.py --send --factory-id 9461375506 --item-id 204014  # 排产
    python factory_lover.py --cancel --factory-id 9362689916 --product-id 15816526452 --send
                                                           # 取消一锅（退原料、进度作废）
    python factory_lover.py --apply-response 报文.txt  # 离线补账（不发包）
    python factory_lover.py --selftest                # 离线自检（不发包）
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lover_journal as journal  # noqa: E402  （操作日志）
import catalog  # noqa: E402  （产品 material/time_produce/exp + 工厂 product 列表）
import credentials  # noqa: E402
from lover_api import (  # noqa: E402
    boxed,
    build_request_text,
    build_signed_body,
    post_raw,
    signing_payload,
)

HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
OUT_DIR = paths.RESPONSES_DIR

ENDPOINT_HARVEST = "factory/harvest"
ENDPOINT_PRODUCE = "factory/produce"
ENDPOINT_CANCEL = "factory/producecancel"
PATH_HARVEST = "/v1/game/farm/factory/harvest"
PATH_PRODUCE = "/v1/game/farm/factory/produce"
PATH_CANCEL = "/v1/game/farm/factory/producecancel"

# 客户端 bundle 常量表（catch/farm-js/main-index.js）：
# FACTORY_PRODUCE = 9 / FACTORY_HARVEST = 10 / FACTORY_CANCEL_PRODUCE = 470
MSG_FACTORY_PRODUCE = 9
MSG_FACTORY_HARVEST = 10
MSG_FACTORY_CANCEL = 470
MSG_WAREHOUSE_CHANGE = 102
MSG_BASIC_INFO = 103

DEFAULT_TIMEOUT = 20.0
SOURCE_HARVEST = "factory-harvest"
SOURCE_PRODUCE = "factory-produce"
SOURCE_CANCEL = "factory-cancel"

# 客户端收获请求里这两个参数是**常量**（字面量照抄，别"聪明"地省略 —— 签名要逐字节一致）
HARVEST_RAINBOW_COIN = "0"
HARVEST_RAINBOW_DISCOUNT = "undefined"


# ============================================================================
# 一、配置表：产品（原料/时长/经验/解锁）与工厂（能产什么、几个槽位）
# ============================================================================

def product_config(item_id: object) -> dict:
    """工厂产品配置 → `{"name","material":[{id,count}],"time_produce"(秒),"exp","level_unlock"}`。

    实测对上：红糖 204014 material=[{id:201004,count:1}]（响应 items_cost 甘蔗×1）、
    time_produce=1200（响应 left_time≈1199985ms）、exp=4（收获响应 exp_inc=4）。
    """
    cat = catalog.get_catalog()
    info: dict = {"name": cat.name(item_id) or "", "material": [], "time_produce": None,
                  "exp": 0, "level_unlock": None}
    raw = (cat.products.get(int(item_id)) if num(item_id) is not None else {}) or {}
    raw = raw.get("raw_config") or {}
    if raw:
        info["name"] = raw.get("name") or info["name"]
        material = raw.get("material")
        if isinstance(material, list):
            info["material"] = [{"id": num(m.get("id")), "count": int(num(m.get("count")) or 0)}
                                for m in material if isinstance(m, dict)]
        for key in ("time_produce", "exp", "level_unlock"):
            if raw.get(key) is not None:
                info[key] = raw[key]
    return info


@functools.lru_cache(maxsize=512)
def _products_cached(cat_id: int, factory_item_id: int) -> tuple[int, ...]:
    """`factory_products` 的缓存体：配置表是静态的，解析结果可以一直复用。

    `cat_id`（`id(catalog.get_catalog())`）进键：`--account` / 换配置表时会换对象，
    缓存自然失效，不会串到另一份配置上。（2026-10-19：一次 build_pages 里
    `factory_products` 被调 **37 万次**，全花在重复解析 raw_config 上。）
    """
    cat = catalog.get_catalog()
    entry = cat.buildings.get(int(factory_item_id)) if num(factory_item_id) is not None else None
    raw = (entry or {}).get("raw_config") or {}
    products = raw.get("product")
    if isinstance(products, list):
        return tuple(int(x) for x in products if num(x) is not None)
    return tuple(int(p["item_id"]) for p in (entry or {}).get("produced_products") or []
                 if num(p.get("item_id")) is not None)


def factory_products(factory_item_id: object) -> list[int]:
    """一座工厂能产什么 → 配置表 `product` 列表（如 105005 → [204014,204015,204016]）。

    返回**新的 list**（缓存体是 tuple）：调用方随便改，不会污染别处的缓存。
    """
    fid = num(factory_item_id)
    if fid is None:
        return []
    return list(_products_cached(id(catalog.get_catalog()), int(fid)))


def factory_label(item_id: object) -> str:
    return catalog.get_catalog().label(item_id)


def num(value: object) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def human_ms(ms: object) -> str:
    """毫秒 → 人话（与 plant 脚本同款口径；left_time<=0 → 已完工）。"""
    value = num(ms)
    if value is None:
        return "—"
    if value <= 0:
        return "已完工"
    minutes, seconds = divmod(value // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}小时{minutes:02d}分"
    if minutes:
        return f"{minutes:02d}分{seconds:02d}秒"
    return f"{seconds}秒"


#: 服务端「完工章」的提前量护栏（毫秒）。`left_time<=0` 但绝对完工时刻还差
#: 不到这么久 → 以绝对时刻为准，先别收（实测提前量 74~217 秒，给到 5 分钟）。
EARLY_STAMP_GUARD_MS = 5 * 60_000


def product_left_ms(product: dict, *, now_ms: int | None = None) -> int | None:
    """一锅产品的剩余毫秒 —— **「待收」的唯一判定口径**（`<=0` = 已完工）。

    这里踩过一个真坑（2026-10-17 用户报「糕点铺一直显示一个玉米松饼待收」）：
    `left_time` 缺失时顺手写 `(num(...) or 0)` 会把它当成「剩余 0」= 完工，
    于是一锅刚排上、字段还没下发的产品立刻变成「待收」，永远收不掉。
    服务端对完工锅的表达是 `left_time=-1`（负数），**不是缺字段**，所以：

    **2026-10-17 第二个坑**：`left_time` 是「**采集那一刻**的剩余量」，不会自己走。
    采样里它还是 28.7 分钟，可墙钟早过了 40 分钟 —— 于是「已完工的锅」永远显示在产、
    自动收工厂一轮轮空转（用户报「自动化完全是无效的状态」）。所以：

    **两个信号的优先级不一样**（这条必须按顺序判，顺序反了就会两头错）：

    1. `left_time <= 0`（服务端明确说「完工了」，实际发的是 `-1`）→ **就是完工**，
       绝不能被时钟推翻 —— 完工锅的 `produce_start_time` 有时是「上一锅的开工时刻」，
       拿它去加时长会算出一个还在产的假象，于是「已完工却收不了」；
    2. `left_time > 0` → 它只是**写入那一刻**的剩余量，会停在原地。有
       `produce_start_time` + 配置 `time_produce` 就按**绝对完工时刻**用墙钟扣减
       （队列里第二锅的 `produce_start_time` 就是它真正的开工时刻，一样成立）；
    3. 缺 `left_time` → 有绝对时刻就用绝对时刻；两样都没有 → `None`
       （**未知，按「在产」处理**，绝不判成待收）。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    value = num(product.get("left_time"))
    start = num(product.get("produce_start_time"))
    seconds = num(product_config(num(product.get("item_id"))).get("time_produce"))
    absolute = (int(start) + int(seconds) * 1000 - now
                if start is not None and int(start) > 0 and seconds else None)
    if value is not None and value <= 0:
        # 服务端盖了「完工」章 —— 但它**比真实完工早 1~3.5 分钟**。
        # 2026-11-19 真库取证（`factory-harvest` 的 20009 那几发）：
        #   left=-1 时 `start + time_produce` 还差 74 / 115 / 201 / 217 秒才到点，
        #   照「left<=0 就收」发过去必吃 20009（产品还没好）。
        # 所以绝对时刻更准：**只差一小会儿**就以它为准，别急这一两分钟。
        # 但 `produce_start_time` 有时是「上一锅的开工时刻」（2026-10-17 那个坑），
        # 算出个很远的未来就说明它不可信 —— 超过护栏就仍然听服务端那枚章。
        if absolute is not None and 0 < absolute <= EARLY_STAMP_GUARD_MS:
            return absolute
        return value                     # 服务端盖了「完工」章，说了算
    if absolute is not None:
        return absolute
    return value


def produce_start_ms(product: dict, item_id: object, op_time: object) -> int | None:
    """这一锅的**开工时刻**（绝对毫秒）—— `product_left_ms` 唯一能扣墙钟的锚点。

    服务端通常直接下发 `produce_start_time`，且队列第二锅给的是**未来时刻**
    （实测：牛饲料 op_time=…542849、left_time=1197697、start=…540546，
    即 `start = op_time + (left_time − 时长)`）。

    响应没下发时按同一公式反推（`left_time` 是相对 op_time 的，减掉一锅时长就是
    已经过去的部分）；`op_time` 也没有就返回 None —— 宁可按「在产」等一轮，
    也不要凭空判成完工去白发收获请求。
    """
    start = num(product.get("produce_start_time"))
    if start is not None and int(start) > 0:
        return int(start)
    left = num(product.get("left_time"))
    seconds = num(product_config(num(item_id)).get("time_produce"))
    base = num(op_time)
    if left is None or not seconds or base is None or int(base) <= 0:
        return None
    return int(base) + (int(left) - int(seconds) * 1000)


def product_due_ms(product: dict, *, base_ms: int | None = None) -> int | None:
    """这一锅的**绝对完工时刻**（毫秒）—— 排程/看板倒计时用它，判不了给 None。

    * 有 `produce_start_time` + 配置时长 → `start + 时长`（与快照多旧完全无关）；
    * 否则 `base_ms + left_time`（`left_time` 相对**写入它的那一刻**，`base_ms` 就是那个锚点，
      传快照时刻即可）；
    * 两样都凑不齐 → None（不猜）。
    """
    start = num(product.get("produce_start_time"))
    seconds = num(product_config(num(product.get("item_id"))).get("time_produce"))
    if start is not None and int(start) > 0 and seconds:
        return int(start) + int(seconds) * 1000
    left = num(product.get("left_time"))
    base = num(base_ms)
    if left is None or base is None:
        return None
    return int(base) + int(left)


def is_ready_product(product: dict, *, now_ms: int | None = None) -> bool:
    """这锅是不是「已完工待收」—— 未知一律**不算**完工（少收一轮没损失，误收会白发请求）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    hold = num(product.get("_hold_until"))
    if hold is not None and hold > now:
        return False        # 服务端刚说过「还没好」（20009）→ 到点前别再收它
    left = product_left_ms(product, now_ms=now)
    return left is not None and left <= 0


#: 收到 `20009`（还没完工）后，本地把这几锅按到点前不再尝试 → 最短/最长按住多久
HARVEST_HOLD_MIN_MS = 60_000
HARVEST_HOLD_MAX_MS = 5 * 60_000
#: 本地「别再急着收」的台账（`{"<product_id>": 到点毫秒}`，JSON 存 meta）
META_HARVEST_HOLD = "factory.harvest.hold"


def harvest_hold(store, *, now_ms: int | None = None) -> dict[int, int]:
    """还没到点的「按住了别收」清单（过期的顺手滤掉；读不到就当空）。"""
    if store is None:
        return {}
    try:
        raw = store.get_meta(META_HARVEST_HOLD) or ""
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
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    out: dict[int, int] = {}
    for key, value in loaded.items():
        try:
            pid, until = int(key), int(value)
        except (TypeError, ValueError):
            continue
        if until > now:
            out[pid] = until
    return out


def hold_harvest(store, products: list[dict] | None,
                 *, now_ms: int | None = None) -> dict[int, int]:
    """收到 `20009` 后记账：这几锅**到点前别再收**。

    为什么需要：`20009「还没完工」`说明本地那份快照比服务端乐观。
    以前这条错误让整轮判失败 → 退避 2 分钟 → 下一轮快照里的 `left_time` 还是那个
    早就该「完工」的值 → 又发一次 → 又是 20009（156 号一天几十次）。
    按住到「算出来的完工时刻 + 10 秒」，那一发就不会再白打。

    到点时刻取 `produce_start_time + time_produce`（没有就按 2 分钟），
    再用 `[1 分钟, 5 分钟]` 夹一下 —— 太短压不住，太长会拖慢真正的收货。
    """
    if store is None:
        return {}
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    blocked = harvest_hold(store, now_ms=now)
    for product in (products or []):
        if not isinstance(product, dict):
            continue
        pid = num(product.get("product_id"))
        if pid is None:
            continue
        start = num(product.get("produce_start_time"))
        seconds = num(product_config(num(product.get("item_id"))).get("time_produce"))
        wait = (int(start) + int(seconds) * 1000 + 10_000 - now
                if start is not None and int(start) > 0 and seconds else 120_000)
        wait = max(HARVEST_HOLD_MIN_MS, min(int(wait), HARVEST_HOLD_MAX_MS))
        blocked[int(pid)] = now + wait
    try:
        store.set_meta(META_HARVEST_HOLD,
                       json.dumps({str(pid): until for pid, until in blocked.items()},
                                  sort_keys=True))
    except Exception:  # noqa: BLE001 —— 记不上最多是下次再撞一次，别让功能挂掉
        pass
    return blocked


# ============================================================================
# 二、从库里读工厂现状（当前快照，毫秒级、不发包）
# ============================================================================

@dataclass
class Factory:
    """一座工厂的当前快照：本体行 + 在产产品行（来自 farm_factory / farm_factory_product）。

    `now_ms` 是「拿什么时刻当现在」来算剩余：页面一次渲染、一份响应的一次回写判定，
    都该用**同一个**基准时刻，否则同一屏里的几行会各算各的。缺省（None）= 真实当前时刻。
    """

    row: dict
    products: list[dict] = field(default_factory=list)
    now_ms: int | None = None

    @property
    def id(self) -> int:
        return int(self.row["id"])

    @property
    def item_id(self) -> int:
        return int(self.row["item_id"])

    @property
    def name(self) -> str:
        return factory_label(self.item_id)

    @property
    def capacity(self) -> int:
        return int(num(self.row.get("capacity")) or 0)

    @property
    def ready(self) -> list[dict]:
        """已完工待收的产品（判定口径见 `product_left_ms`）。

        ⚠ 缺 `left_time` 的锅不算完工（见 `product_left_ms`）——
        这里以前写的是 `(num(left_time) or 0) <= 0`，把「字段没下发」当成「已完工」，
        正是「一直显示一个待收、点收又说不存在」的来源。
        """
        return [p for p in self.products if is_ready_product(p, now_ms=self.now_ms)]

    @property
    def growing(self) -> list[dict]:
        return [p for p in self.products if not is_ready_product(p, now_ms=self.now_ms)]

    @property
    def build_status(self) -> int:
        """`build_status` 原值（0 = 已建好，非 0 = 还在建/升级中）。"""
        return int(num(self.row.get("build_status")) or 0)

    @property
    def building(self) -> bool:
        """这座厂还在建造中吗。

        ⚠ 建造中的工厂在快照里也有 `capacity`（例如 2）与空队列，看起来「有空位」，
        往它排产服务端会回 `20083 建造还未完成`（2026-10-19 13:26 实拍，占着一轮订单，
        整轮被记成失败 → 通道退避 → 后面的删单/提交全被拖慢）。
        所以「能不能排产」一律走 `free_slots`，它在建造中恒为 0。
        """
        return self.build_status != 0

    @property
    def free_slots(self) -> int:
        if self.building:
            return 0
        return max(0, self.capacity - len(self.products))

    def describe(self) -> str:
        bits = [f"{self.name} #{self.id}"]
        if self.building:
            bits.append("建造中（排产会被拒 20083，先别排）")
        if self.ready:
            bits.append("可收 " + "、".join(
                f"{product_label(p.get('item_id'))}(product {p.get('product_id')})"
                for p in self.ready))
        if self.growing:
            bits.append("生产中 " + "、".join(
                f"{product_label(p.get('item_id'))} {human_ms(product_left_ms(p))}"
                for p in self.growing))
        bits.append(f"队列 {len(self.products)}/{self.capacity or '—'}")
        return " ｜ ".join(bits)


def product_label(item_id: object) -> str:
    return catalog.get_catalog().label(item_id)


def load_factories(store, *, now_ms: int | None = None) -> list[Factory]:
    """当前快照的工厂 + 各自的在产产品（排序：工厂 item_id，产品按 product_id）。

    `now_ms` 传了就整套都用这个时刻算剩余（喂同一次判定的统一基准）。
    """
    if store is None:
        return []
    factories = [Factory(row=row, now_ms=now_ms) for row in
                 store.table_rows("farm_factory") if num(row.get("id")) is not None]
    by_id = {f.id: f for f in factories}
    held = harvest_hold(store, now_ms=now_ms)      # 20009 后被按住的锅（到点前不算完工）
    for row in store.table_rows("farm_factory_product"):
        owner = by_id.get(int(num(row.get("factory_id")) or 0))
        if owner is not None:
            pid = num(row.get("product_id"))
            if pid is not None and int(pid) in held:
                row = dict(row, _hold_until=held[int(pid)])
            owner.products.append(row)
    for factory in factories:
        factory.products.sort(key=lambda p: num(p.get("product_id")) or 0)
    factories.sort(key=lambda f: (f.item_id, f.id))
    return factories


def _warehouse_index(store) -> dict:
    """`{(category, item_id): count}` —— 读**一次**全表再建索引。

    为什么要它（2026-11-27 实测）：一次 `attach_actions()` 里 327 次 `table_rows` 中有
    **260 次**是同一张表的逐件查询（全都是 `warehouse_count`）——
    每次都要「查 current_snapshot + 查表 + json.loads(extra)」，纯 N+1。
    在 `read_scope()` 里改走这份索引，260 次查询就压成 1 次全表。
    """
    def build() -> dict:
        index: dict = {}
        for row in store.table_rows("farm_warehouse_item"):
            try:
                key = (int(row.get("category") or 0), int(row.get("item_id") or 0))
                index[key] = int(row.get("count") or 0)
            except (TypeError, ValueError):
                continue
        return index

    return store.cached_rows(("warehouse_index",), build)


def warehouse_count(store, item_id: object, category: int = 1) -> int | None:
    """仓库里某道具的数量（category 1=原料/作物，2=工厂产物）；没有这行就是 0。"""
    if store is None:
        return None
    try:
        key = (int(category), int(item_id))
    except (TypeError, ValueError):
        return 0
    # 渲染/规划这类「一次问几百件」的场景走整表索引；单问一件仍精确查（不吃全表）
    if getattr(store, "in_read_scope", None) is not None and store.in_read_scope():
        return int(_warehouse_index(store).get(key, 0))
    rows = store.table_rows("farm_warehouse_item",
                            where={"category": category, "item_id": int(item_id)})
    return int(rows[0].get("count") or 0) if rows else 0


# ============================================================================
# 三、选目标 + 前置校验
# ============================================================================

def select_ready(factories: list[Factory], *, factory_id: object = None,
                 max_products: int = 50) -> tuple[list[Factory], list[str]]:
    """挑出「有完工产品」的工厂 → `(按工厂分组的列表, 跳过说明)`。

    收获请求是**一个 factory_id + 该厂的 product_ids**，所以按工厂分组；
    `factory_id` 给定时只挑那一座（没得收也是明确的「没有」而不是静默跳过）。
    """
    notes: list[str] = []
    picked: list[Factory] = []
    total = 0
    for factory in factories:
        if factory_id is not None and factory.id != int(factory_id):
            continue
        ready = factory.ready
        if not ready:
            if factory_id is not None and factory.id == int(factory_id):
                notes.append(f"工厂 {factory.describe()}：没有完工产品"
                             "（按开工时刻+时长算，都还没到点）")
            continue
        room = max(0, max_products - total)
        if room <= 0:
            notes.append(f"已达单次上限 {max_products} 个，工厂 {factory.id} 的完工产品下次再收")
            continue
        if len(ready) > room:
            notes.append(f"工厂 {factory.id} 只收前 {room} 个（单次上限），其余下次再收")
        picked.append(Factory(row=dict(factory.row), products=ready[:room],
                              now_ms=factory.now_ms))
        total += len(picked[-1].ready)
    if factory_id is not None and not any(f.id == int(factory_id) for f in factories):
        notes.append(f"当前快照里没有工厂 {factory_id}（先 --refresh 或核对 ID）")
    return picked, notes


def precheck_harvest(targets: list[Factory], factories: list[Factory], *,
                     now_ms: int | None = None) -> list[str]:
    """收获前置校验：这些 product 在当前快照里确实还挂在该工厂名下且已完工。

    ⚠ 完工判定只能走 `product_left_ms()`（开工时刻+时长，按墙钟扣减）。
    这里以前读 `num(row.get("left_time"))`，那是**采集那一刻**的相对量、不会自己走：
    一锅早该出炉的牛饲料在库里永远写着 `left_time=597697`，于是
    `select_ready`（走 `is_ready_product`）**选出了它**、`precheck_harvest` 却
    说「还在生产中」→ 每次收获都在自己跟自己打架，自动化一轮不落地空转。
    两边必须是同一把尺子。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    index = {int(f.id): f for f in factories}
    problems: list[str] = []
    for target in targets:
        current = index.get(target.id)
        if current is None:
            problems.append(f"工厂 {target.id} 不在当前快照里（先 --refresh）")
            continue
        live = {int(p.get("product_id")): p for p in current.products
                if num(p.get("product_id")) is not None}
        for product in target.products:
            pid = num(product.get("product_id"))
            row = live.get(int(pid or 0))
            if row is None:
                problems.append(f"product {pid} 已经不在工厂 {target.id} 的队列里"
                                "（可能已被收过）")
                continue
            left = product_left_ms(row, now_ms=now)
            if left is not None and left > 0:
                problems.append(f"product {pid}：还在生产中（还差 {human_ms(left)}），不能收")
    return problems


def precheck_produce(factory: Factory, item_id: int, *, store, level: int | None = None,
                     free_slots: int | None = None) -> list[str]:
    """排产前置校验：产品属于这座工厂、槽位有空、原料够、等级够。"""
    problems: list[str] = []
    if item_id not in factory_products(factory.item_id):
        problems.append(f"{product_label(item_id)} 不是 {factory.name} 能产的产品"
                        f"（能产：{'、'.join(str(x) for x in factory_products(factory.item_id))}）")
        return problems
    cfg = product_config(item_id)
    slots = factory.free_slots if free_slots is None else free_slots
    if slots <= 0:
        problems.append(f"{factory.name} #{factory.id} 队列已满"
                        f"（{len(factory.products)}/{factory.capacity}），收掉完工的再排")
    unlock = cfg.get("level_unlock")
    if level is not None and unlock is not None and unlock > level:
        problems.append(f"{cfg['name'] or item_id} 需要 Lv{unlock}，当前 Lv{level}")
    for material in cfg["material"]:
        if num(material.get("id")) is None:
            continue
        have = warehouse_count(store, material["id"], category=1)
        if have is not None and have < int(material["count"]):
            problems.append(f"原料不够：{product_label(material['id'])} 需要 ×{material['count']}"
                            f"，仓库只有 {have}")
    return problems


def precheck_cancel(factory: Factory, product_id: object, *,
                    now_ms: int | None = None) -> list[str]:
    """取消前置校验：这个 product 还挂在该工厂名下（在生产或完工都可以取消）。

    完工判定与 `precheck_harvest` 同口径（`product_left_ms`）：库里 `left_time` 是
    采集时刻的相对量，早完工的锅它照样写着正数，用它判会漏掉「其实已经能收了」。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    problems: list[str] = []
    pid = num(product_id)
    if pid is None:
        problems.append(f"product_id 不合法：{product_id!r}")
        return problems
    live = {int(p.get("product_id")): p for p in factory.products
            if num(p.get("product_id")) is not None}
    row = live.get(pid)
    if row is None:
        problems.append(f"product {pid} 不在工厂 {factory.id} 的队列里"
                        "（可能已被收掉/取消过）")
        return problems
    left = product_left_ms(row, now_ms=now)
    if left is not None and left <= 0:
        problems.append(f"product {pid} 已经完工（还差 {human_ms(left)}）—— 完工的锅该去"
                        f"「收获」（有产物+经验），取消只退原料不给产物")
    return problems


# ============================================================================
# 四、构造 / 发送请求（与真实报文逐字节同构）
# ============================================================================

@dataclass
class Batch:
    """一条将要发出的工厂请求（收获或生产；dry-run 也照算，含新 ts 与签名）。"""

    endpoint: str            # "factory/harvest" / "factory/produce"
    path: str                # "/v1/game/farm/factory/harvest" / "…/produce"
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str        # access_token 已打码，只用于屏幕展示
    kind: str                # "harvest" / "produce"
    factory_id: int
    item_id: int | None = None      # produce：要排的产品
    product_ids: list[int] = field(default_factory=list)   # harvest：要收的 product

    @property
    def stem(self) -> str:
        if self.kind == "produce":
            tail = self.item_id
        elif self.kind == "cancel":
            tail = self.product_ids[0] if self.product_ids else 0
        else:
            tail = self.product_ids[0] if self.product_ids else 0
        return f"factory-{self.kind}-{self.ts}-{tail}"


def plan_harvest(factory: Factory, token: str | None = None, fv: str | None = None) -> Batch:
    """**不发包**：算出一条收获请求（新 ts / 新签名；参数与抓包 #21019 逐字段同构）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    product_ids = [int(p["product_id"]) for p in factory.ready
                   if num(p.get("product_id")) is not None]
    if not product_ids:
        raise SystemExit(f"✗ 工厂 {factory.describe()} 没有完工产品，无请求可构造")
    params = {
        "factory_id": factory.id,
        "product_ids": ",".join(str(x) for x in product_ids),
        "rainbow_coin": HARVEST_RAINBOW_COIN,
        "rainbow_discount_item": HARVEST_RAINBOW_DISCOUNT,
    }
    body, body_params, ts = build_signed_body(ENDPOINT_HARVEST, params, real_token, used_fv)
    request_text = build_request_text(PATH_HARVEST, body)
    return Batch(endpoint=ENDPOINT_HARVEST, path=PATH_HARVEST, params=params, body=body,
                 ts=ts, signing_payload=signing_payload(PATH_HARVEST, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)),
                 kind="harvest", factory_id=factory.id, product_ids=product_ids)


def plan_produce(factory: Factory, item_id: int, token: str | None = None,
                 fv: str | None = None) -> Batch:
    """**不发包**：算出一条排产请求（新 ts / 新签名；参数与抓包 #21033 同构）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"factory_id": factory.id, "item_id": int(item_id)}
    body, body_params, ts = build_signed_body(ENDPOINT_PRODUCE, params, real_token, used_fv)
    request_text = build_request_text(PATH_PRODUCE, body)
    return Batch(endpoint=ENDPOINT_PRODUCE, path=PATH_PRODUCE, params=params, body=body,
                 ts=ts, signing_payload=signing_payload(PATH_PRODUCE, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)),
                 kind="produce", factory_id=factory.id, item_id=int(item_id))


def plan_cancel(factory: Factory, product_id: object, token: str | None = None,
                fv: str | None = None) -> Batch:
    """**不发包**：算出一条取消生产的请求（新 ts / 新签名；参数与抓包 #21060 同构）。

    参数形态：`factory_id + product_id + item_id`，其中 `item_id` 是**被取消产品**
    自身的 item_id（从库里的产品行取，与 #21060 的 204001 面包同位）。
    """
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    pid = num(product_id)
    if pid is None:
        raise SystemExit(f"✗ 取消生产需要 product_id（收到 {product_id!r}）")
    row = next((p for p in factory.products
                if num(p.get("product_id")) == pid), None)
    if row is None:
        raise SystemExit(f"✗ product {pid} 不在工厂 {factory.describe()} 的队列里")
    item_id = num(row.get("item_id"))
    if item_id is None:
        raise SystemExit(f"✗ product {pid} 的行里没有 item_id，构造不了取消请求")
    params = {"factory_id": factory.id, "product_id": pid, "item_id": int(item_id)}
    body, body_params, ts = build_signed_body(ENDPOINT_CANCEL, params, real_token, used_fv)
    request_text = build_request_text(PATH_CANCEL, body)
    return Batch(endpoint=ENDPOINT_CANCEL, path=PATH_CANCEL, params=params, body=body,
                 ts=ts, signing_payload=signing_payload(PATH_CANCEL, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)),
                 kind="cancel", factory_id=factory.id, item_id=int(item_id),
                 product_ids=[pid])


def verify_batch(batch: Batch, token: str | None = None, fv: str | None = None) -> None:
    """发送前的**本地自洽校验**：从 body 反推参数重算签名，必须与 body 里的 sig 一致。"""
    body_params = {}
    for chunk in batch.body.split("&"):
        key, _, value = chunk.partition("=")
        body_params[key] = value
    again = signing_payload(batch.path, body_params)
    if again != batch.signing_payload or not batch.body.endswith(f"&sig={body_params['sig']}"):
        raise SystemExit("✗ 内部错误：body 与签名不自洽，已中止（没有发出任何请求）")


def send_batch(batch: Batch, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False) -> tuple[str, str, int, str, Path, Path]:
    """发**一条**请求（不重试），原始报文落盘 → `(请求原文, 响应原文, 状态码, 响应体, 两个路径)`。"""
    request_text, response_text, status, payload = post_raw(batch.path, batch.body, timeout,
                                                            use_proxy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    req_path = OUT_DIR / f"{batch.stem}.req.txt"
    resp_path = OUT_DIR / f"{batch.stem}.resp.txt"
    req_path.write_text(request_text + "\n", encoding="utf-8")
    resp_path.write_text(response_text + "\n", encoding="utf-8")
    # 操作日志：请求/响应正文进 journal/*.jsonl，索引进 op_log（按偏移读，日志再大也不卡）
    journal.record(kind={"harvest": "factory_harvest", "produce": "factory_produce", "cancel": "factory_cancel"}.get(getattr(batch, "kind", ""), "other"), action=f"工厂 {getattr(batch, 'factory_id', '')} {getattr(batch, 'kind', '')}",
                   endpoint=batch.path,
                   request_text=request_text, response_text=response_text,
                   status=status, payload=payload,
                   req_path=req_path, resp_path=resp_path, note=batch.stem)
    return request_text, response_text, status, payload, req_path, resp_path


# ============================================================================
# 五、按响应回写数据库
# ============================================================================

@dataclass
class ApplyReport:
    """一次回写的结果（成功失败都返回，由调用方决定怎么报）。"""

    ok: bool = False
    applied: bool = False
    kind: str = ""                    # harvest / produce
    op_time: int | None = None
    farm_id: str = ""
    factory_id: int | None = None
    product_ids: list[int] = field(default_factory=list)   # harvest：出队的；produce：入队的
    items: list[dict] = field(default_factory=list)        # 仓库变动（inc/cost 都在这）
    exp_inc: int = 0
    produced: list[dict] = field(default_factory=list)     # produce：入队的产品明细
    mutations: list[int] = field(default_factory=list)
    log_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out: list[str] = []
        for entry in self.produced:
            out.append(f"  工厂 {entry['factory_id']} 队列 + product {entry['product_id']}"
                       f"（{entry['name'] or entry['item_id']}，"
                       f"left_time={entry['left_time']} ≈ {human_ms(entry['left_time'])}）")
        for pid in self.product_ids:
            if self.kind == "harvest":
                out.append(f"  product {pid} → 出队")
            elif self.kind == "cancel":
                out.append(f"  product {pid} → 取消出队（进度作废）")
        for item in self.items:
            mark = "入库" if item["kind"] == "inc" else "扣料"
            created = "（仓库里新建这行）" if item.get("created") else ""
            out.append(f"  仓库 category={item['category']} {product_label(item['item_id'])}"
                       f" {item['before']} → {item['after']}（{mark}）{created}")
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
            return (f"已回写数据库：出队 {len(self.product_ids)} 个产品 ｜ 入库 "
                    f"{sum(int(i['count']) for i in self.items if i['kind'] == 'inc')} 件 ｜ "
                    f"经验 +{self.exp_inc} ｜ mutation {len(self.mutations)} 条 ｜ "
                    f"流水 {len(self.log_ids)} 条")
        if self.kind == "cancel":
            return (f"已回写数据库：取消 {len(self.product_ids)} 锅生产（出队） ｜ 退原料 "
                    f"{sum(int(i['count']) for i in self.items if i['kind'] == 'inc')} 件 ｜ "
                    f"mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条")
        return (f"已回写数据库：入队 {len(self.produced)} 个产品 ｜ "
                f"扣料 {sum(int(i['count']) for i in self.items if i['kind'] == 'cost')} 件 ｜ "
                f"mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条")


def parse_factory_response(doc: object) -> dict:
    """解出工厂响应里的所有段 → 归好类的 dict（收获/生产/取消共用一个解析器）。"""
    out: dict = {"harvest_ids": [], "produced": [], "factory_id": None,
                 "items_inc": {}, "items_cost": {}, "exp_inc": 0, "op_time": None,
                 "farm_id": "", "cancel": None}
    messages = (doc.get("messages") if isinstance(doc, dict) else None) or []
    for message in messages:
        if not isinstance(message, dict):
            continue
        out["op_time"] = num(message.get("op_time")) or out["op_time"]
        out["farm_id"] = str(message.get("farm_id") or out["farm_id"])
        if num(message.get("factory_id")) is not None:
            out["factory_id"] = int(message["factory_id"])
        msg_type = num(message.get("msg_type"))
        if msg_type == MSG_FACTORY_CANCEL:
            # ⚠ 470 段不回显被取消的 product_id（product_id=0、products=[]）——
            # 回写时必须把请求里的 product_id 传进来（见 apply_factory_cancel_response）。
            out["cancel"] = {"factory_id": num(message.get("factory_id")),
                             "product_item_id": num(message.get("product_item_id")),
                             "produce_status": num(message.get("produce_status"))}
        if msg_type == MSG_FACTORY_HARVEST and isinstance(message.get("product_ids"), list):
            out["harvest_ids"] += [int(x) for x in message["product_ids"]
                                   if num(x) is not None]
        if msg_type == MSG_FACTORY_PRODUCE:
            factory_id = num(message.get("factory_id"))
            for product in message.get("products") or []:
                if isinstance(product, dict) and num(product.get("product_id")) is not None:
                    out["produced"].append({**product, "factory_id": factory_id})
        for house in message.get("warehouses") or []:
            if not isinstance(house, dict):
                continue
            category = num(house.get("category")) or 0
            for inc in house.get("items_inc") or []:
                if isinstance(inc, dict) and num(inc.get("item_id")) is not None:
                    key = (category, int(inc["item_id"]))
                    out["items_inc"][key] = out["items_inc"].get(key, 0) \
                        + int(num(inc.get("count")) or 0)
            for cost in house.get("items_cost") or []:
                if isinstance(cost, dict) and num(cost.get("item_id")) is not None:
                    key = (category, int(cost["item_id"]))
                    out["items_cost"][key] = out["items_cost"].get(key, 0) \
                        + int(num(cost.get("count")) or 0)
        if num(message.get("exp_inc")) is not None:
            out["exp_inc"] += int(num(message.get("exp_inc")))
    return out


ENDPOINT_OF_KIND = {"harvest": PATH_HARVEST, "produce": PATH_PRODUCE, "cancel": PATH_CANCEL}


def _apply_warehouse(store, deltas: dict[tuple, int], kind: str, report: ApplyReport,
                     note: str) -> None:
    """仓库增量/扣减（inc 加数、cost 减数；没有这行且是 inc 就新增）。"""
    for (category, item_id), delta in deltas.items():
        if not delta:
            continue
        key = {"category": category, "item_id": item_id}
        rows = store.table_rows("farm_warehouse_item", where=key)
        endpoint = ENDPOINT_OF_KIND.get(kind, PATH_HARVEST)
        if rows:
            before = int(rows[0].get("count") or 0)
            after = before + delta
            if after < 0:
                report.notes.append(f"⚠ 仓库 {product_label(item_id)} 扣成负数（{after}），"
                                    "按 0 记（快照可能落后于服务端）")
                after = 0
            mark_note = {"harvest": "工厂收获入库", "produce": "生产扣料",
                         "cancel": "取消退还原料"}.get(kind, "工厂仓库变动")
            mid = store.update_row("farm_warehouse_item", key, {"count": after},
                                   endpoint=endpoint, status="applied",
                                   note=f"{mark_note}（{note}）" if note else mark_note)
            report.mutations.append(mid)
            report.items.append({"kind": "inc" if delta > 0 else "cost", "category": category,
                                 "item_id": item_id, "count": abs(delta),
                                 "before": before, "after": after, "created": False})
        elif delta > 0:
            try:
                store.add_row("farm_warehouse_item",
                              {"category": category, "item_id": item_id}, {"count": delta},
                              endpoint=endpoint,
                              note={"harvest": "工厂收获入库（首次出现该道具）",
                                    "cancel": "取消退还原料（首次出现该道具）",
                                    }.get(kind, "工厂仓库变动（首次出现该道具）"))
            except SystemExit as exc:
                report.notes.append(f"仓库新增 {key} 失败：{exc}")
                continue
            report.items.append({"kind": "inc", "category": category, "item_id": item_id,
                                 "count": delta, "before": 0, "after": delta, "created": True})
        else:
            report.notes.append(f"仓库里没有 {key}，跳过扣减（下次取数会自然校准）")


# 服务端对「工厂收获」的已知拒绝码 → 人话（不认识的就只给码）
FACTORY_RESULT_NOTES = {
    # 产品已不在队列（请先添加产品）：可能已在游戏里收过 / 别的设备收过，
    # 本地旧快照还留着那条「完工待收」的幽灵产品 → 收割就被这样拒掉。
    20104: "产品已不在队列 —— 已在别处收掉，本地会清掉这条过期记录",
    # 建造中的工厂在快照里也有 capacity 和空队列，看起来「有空位」→ 排产被拒。
    # 2026-10-19 13:26 实拍：每一轮订单都往建造中的 105007 排一次，整轮被记成失败。
    20083: "建造还未完成 —— 本地会把这座厂的空位按 0 算，先不排它",
    # 还没完工：本地快照说「好了」，服务端说「没好」（快照的 left_time 提前 1~3.5 分钟）。
    # 本地会把这几锅按到「算出来的完工时刻」之后，到点前不再收。
    20009: "还没完工 —— 本地快照比服务端乐观，已把这几锅按到点前不再收",
}


def factory_result_note(code: object) -> str:
    """工厂业务返回码 → 人话。"""
    try:
        return FACTORY_RESULT_NOTES.get(int(code), "")   # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""


def prune_stale_products(store, *, factory_id: object, product_ids: object,
                         reason: str = "") -> int:
    """收割被「产品已不在队列」拒绝后，把本地旧快照里那些**幽灵产品**删掉。

    为什么这么做：工厂收获的响应成功时是 `result==1` + `product_ids`（出队），
    但**失败时（如 20104）响应里没有这些字段** —— 服务端只是拒绝。如果本地不清，
    看板上会一直摆着「完工待收」，下次还会打一发注定被拒的请求（这次就是 11:55 那发）。

    这里用 `drop_row` 把它们从 `farm_factory_product` 里删掉（连归档 JSON 一起摘），
    下次取 panorama 时服务端的真实队列会再对齐一次，所以删错了也无妨。
    """
    removed = 0
    for pid in (product_ids or []):
        pid = num(pid)
        if pid is None:
            continue
        try:
            store.drop_row("farm_factory_product", {"product_id": pid},
                           endpoint="/v1/game/farm/factory/harvest",
                           status="applied",
                           note=(reason or "收割被拒（产品已不在队列），清掉幽灵产品"))
            removed += 1
        except SystemExit:
            # 可能已经不在了（重复点击 / 已经清过）：不算错
            continue
    return removed


def apply_factory_harvest_response(store, doc: object, *, source: str = "", note: str = "",
                                   force: bool = False) -> ApplyReport:
    """收获响应回写：product **出队（删行）** + 产物入库 + 经验 + 流水。

    只在服务端确认成功（`result==1`）时调用。幂等键 = `factory-harvest:<op_time>`，
    与流水表里逐产品的 `factory-harvest:<op_time>:<product_id>` 做前缀比对。
    """
    return _apply_factory_response(store, doc, kind="harvest", source=source, note=note,
                                   force=force)


def apply_factory_produce_response(store, doc: object, *, source: str = "", note: str = "",
                                   force: bool = False) -> ApplyReport:
    """生产响应回写：product **入队（加行）** + 扣原料 + 流水。

    幂等键 = `factory-produce:<op_time>`。产品行的 `doubleCollect/onBoard/onBoardIndex/time`
    是**非列字段**，落在业务行的 extra（`load_document()` 读回来时与真实报文同构）。
    """
    return _apply_factory_response(store, doc, kind="produce", source=source, note=note,
                                   force=force)


def apply_factory_cancel_response(store, doc: object, *, product_id: object,
                                  source: str = "", note: str = "",
                                  force: bool = False) -> ApplyReport:
    """取消生产响应回写：product **出队（删行）** + **原料退还** + 流水（kind=cancel）。

    ⚠ 470 响应**不回显**被取消的 product_id（product_id=0、products=[]），
    所以必须由调用方把**请求里的 product_id** 传进来 —— 这是回写的锚点。
    幂等键 = `factory-cancel:<op_time>:<product_id>`。
    """
    return _apply_factory_response(store, doc, kind="cancel", source=source, note=note,
                                   force=force, product_id=product_id)


def _apply_factory_response(store, doc: object, *, kind: str, source: str, note: str,
                            force: bool, product_id: object = None) -> ApplyReport:
    report = ApplyReport(kind=kind)
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if doc.get("result") != 1:
        report.errors.append(f"服务端没有受理（result={doc.get('result')}），不回写数据库")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    parsed = parse_factory_response(doc)
    op_time = parsed["op_time"]
    stamp = op_time or "unknown"
    prefix = {"harvest": SOURCE_HARVEST, "produce": SOURCE_PRODUCE,
              "cancel": SOURCE_CANCEL}[kind]
    endpoint = ENDPOINT_OF_KIND[kind]
    key = source or f"{prefix}:{stamp}"

    # 幂等（先判后改）：同源响应只补一次账（前缀比对 —— 流水表里的 source 带 :product_id 后缀）
    done = [row for row in store.factory_log(limit=200)
            if str(row.get("source") or "").startswith(f"{key}:")]
    if done and not force:
        report.errors.append(
            f"这份响应已经补过账（factory_log 里有 {len(done)} 条同源记录，幂等键 {key}）；"
            "确认要再应用一次就加 --force")
        return report

    report.op_time = op_time
    report.farm_id = parsed["farm_id"]
    report.factory_id = parsed["factory_id"]

    if kind == "harvest":
        pids = list(dict.fromkeys(parsed["harvest_ids"]))
        if not pids:
            report.errors.append("响应里没有 msg_type 10 的 product_ids —— 不知道哪些出队，拒绝回写")
            return report
        report.product_ids = pids
        factory_id = parsed["factory_id"]
        for pid in pids:
            rows = store.table_rows("farm_factory_product", where={"product_id": pid})
            if not rows:
                report.notes.append(f"product {pid} 不在当前快照的队列里，跳过删行"
                                    "（可能已收过，或这份响应与本代快照对不上）")
                continue
            row = rows[0]
            if factory_id is not None and num(row.get("factory_id")) not in (None, factory_id):
                report.notes.append(f"product {pid} 挂在工厂 {row.get('factory_id')} 名下，"
                                    f"与响应的 factory_id={factory_id} 不一致（以响应为准）")
            try:
                mid = store.drop_row("farm_factory_product", {"product_id": pid},
                                     endpoint=endpoint, status="applied",
                                     note=(f"工厂收获出队（{note}）" if note else "工厂收获出队"))
            except SystemExit as exc:
                report.errors.append(f"product {pid} 出队失败：{exc}")
                continue
            report.mutations.append(mid)
            # 流水：逐 product 一条（幂等键带 :product_id，与收获/种植同款口径）
            item_id = num(row.get("item_id"))
            cfg = product_config(item_id) if item_id else {"name": "", "exp": 0}
            log_id, _ = store.log_factory(
                kind="harvest", factory_id=num(row.get("factory_id")) or factory_id or 0,
                product_id=pid, item_id=item_id, item_name=cfg["name"],
                count=1, exp_inc=cfg.get("exp") or 0,
                left_time=num(row.get("left_time")),
                produce_start_time=num(row.get("produce_start_time")),
                farm_id=parsed["farm_id"], op_time=op_time, endpoint=endpoint,
                source=f"{key}:{pid}", note=note or "工厂收获出队→入库")
            if log_id:
                report.log_ids.append(log_id)
        if not report.mutations:
            report.errors.append("没有一个 product 能在当前快照里定位并出队，未做任何回写")
            return report
    elif kind == "cancel":
        pid = num(product_id)
        if pid is None:
            report.errors.append("取消回写必须传 product_id —— 470 响应不回显是哪锅"
                                 "（product_id=0），锚点只能来自请求本身")
            return report
        report.product_ids = [pid]
        rows = store.table_rows("farm_factory_product", where={"product_id": pid})
        if not rows:
            report.errors.append(f"product {pid} 不在当前快照的队列里，取消无从回写"
                                 "（可能已被收掉/取消过；先刷新快照再试）")
            return report
        row = rows[0]
        factory_id = parsed["factory_id"]
        if factory_id is not None and num(row.get("factory_id")) not in (None, factory_id):
            report.notes.append(f"product {pid} 挂在工厂 {row.get('factory_id')} 名下，"
                                f"与响应的 factory_id={factory_id} 不一致（以响应为准）")
        try:
            mid = store.drop_row("farm_factory_product", {"product_id": pid},
                                 endpoint=endpoint, status="applied",
                                 note=(f"取消生产出队（{note}）" if note else "取消生产出队"))
        except SystemExit as exc:
            report.errors.append(f"product {pid} 取消出队失败：{exc}")
            return report
        report.mutations.append(mid)
        item_id = num(row.get("item_id"))
        cfg = product_config(item_id) if item_id else {"name": ""}
        refund = "、".join(f"{product_label(iid)}×{cnt}" for (cat, iid), cnt
                           in parsed["items_inc"].items() if cat == 1)
        log_id, _ = store.log_factory(
            kind="cancel", factory_id=num(row.get("factory_id")) or factory_id or 0,
            product_id=pid, item_id=item_id, item_name=cfg["name"],
            left_time=num(row.get("left_time")),
            produce_start_time=num(row.get("produce_start_time")),
            material_cost=refund,
            farm_id=parsed["farm_id"], op_time=op_time, endpoint=endpoint,
            source=f"{key}:{pid}", note=note or "取消生产：出队+退原料")
        if log_id:
            report.log_ids.append(log_id)
    else:
        produced = parsed["produced"]
        if not produced:
            report.errors.append("响应里没有 msg_type 9 的 products —— 不知道排了什么，拒绝回写")
            return report
        # ⚠ msg_type 9 的 `products[]` 可以是**整座厂的队列**（实测：糕点铺把早已完工、
        # `left_time=-1` 的两锅也一起回显了）。完工锅只是「待收」，**绝不是本次新排的锅**：
        # 把它当新锅写回队列，就会凭空多出一锅「永远收不掉的待收」，点收获还报 20104。
        fresh: list[dict] = []
        stale: list[dict] = []
        # 判定「这锅当时完工没有」要用**响应的 op_time**，不是「现在」：
        # 补账可能发生在几小时之后，用 now 会把当时刚排上的锅全判成完工（拒绝回写）。
        seen_at = num(parsed["op_time"])
        for product in produced:
            (stale if is_ready_product(product, now_ms=seen_at) else fresh).append(product)
        if stale:
            names = "、".join(f"{product_label(p.get('item_id'))}(product {p.get('product_id')})"
                             for p in stale[:4])
            report.notes.append(
                f"响应 products[] 里有 {len(stale)} 锅已完工（left_time<=0：{names}），"
                "它们不是本次排产的新锅 —— 已跳过，等「收完工」出队；"
                "写进队列会变成一直收不掉的假待收")
        if not fresh:
            report.errors.append(
                "响应 products[] 里没有「在产」的新锅（全是已完工/状态未知的锅）—— 拒绝回写；"
                "这种响应不能证明排产成功，写回去只会多出假待收")
            return report
        for product in fresh:
            pid = num(product.get("product_id"))
            factory_id = num(product.get("factory_id")) or parsed["factory_id"]
            item_id = num(product.get("item_id"))
            if pid is None or factory_id is None:
                report.notes.append(f"响应里的产品缺 product_id/factory_id，跳过：{product}")
                continue
            factory_rows = store.table_rows("farm_factory", where={"id": factory_id})
            if not factory_rows:
                report.notes.append(f"当前快照里没有工厂 {factory_id}，跳过（下次取数会自然校准）")
                continue
            existing = store.table_rows("farm_factory_product", where={"product_id": pid})
            # `produce_start_time` 是「这一锅真正开工的时刻」，也是 `product_left_ms`
            # 唯一能按墙钟扣减的锚点；响应没下发就按 `op_time + (left_time − 时长)` 反推
            # （公式见 `produce_start_ms`）。缺了它，早该出炉的锅会永远显示在产。
            start = produce_start_ms(product, item_id, op_time)
            values = {"factory_id": factory_id,
                      "factory_item_id": num(factory_rows[0].get("item_id")),
                      "item_id": item_id,
                      "left_time": num(product.get("left_time")),
                      "produce_start_time": start,
                      "doubleCollect": num(product.get("doubleCollect")) or 0,
                      "onBoardIndex": num(product.get("onBoardIndex")) or 0,
                      "onBoard": num(product.get("onBoard")) or 0,
                      "time": num(product.get("time"))}
            if existing:
                mid = store.update_row("farm_factory_product", {"product_id": pid},
                                       {"left_time": values["left_time"],
                                        "produce_start_time": values["produce_start_time"]},
                                       endpoint=endpoint, status="applied",
                                       note=(f"工厂重新排产（{note}）" if note else "工厂重新排产"))
            else:
                try:
                    mid = store.add_row("farm_factory_product", {"product_id": pid, "id": factory_id},
                                        values, endpoint=endpoint, status="applied",
                                        note=(f"工厂排产入队（{note}）" if note else "工厂排产入队"))
                except SystemExit as exc:
                    report.errors.append(f"product {pid} 入队失败：{exc}")
                    continue
            report.mutations.append(mid)
            cfg = product_config(item_id) if item_id else {"name": ""}
            report.produced.append({"product_id": pid, "factory_id": factory_id,
                                    "item_id": item_id, "name": cfg["name"],
                                    "left_time": values["left_time"]})
            log_id, _ = store.log_factory(
                kind="produce", factory_id=factory_id, product_id=pid, item_id=item_id,
                item_name=cfg["name"], left_time=values["left_time"],
                produce_start_time=values["produce_start_time"],
                material_cost="、".join(f"{product_label(iid)}×{cnt}"
                                        for (_cat, iid), cnt in parsed["items_cost"].items()),
                farm_id=parsed["farm_id"], op_time=op_time, endpoint=endpoint,
                source=f"{key}:{pid}", note=note or "工厂排产扣料→入队")
            if log_id:
                report.log_ids.append(log_id)
        if not report.mutations:
            report.errors.append("没有一个产品能入队，未做任何回写")
            return report

    # 仓库：收获入库（items_inc，通常 category=2）/ 生产扣料（items_cost，category=1）
    _apply_warehouse(store, parsed["items_inc"], kind, report, note)
    _apply_warehouse(store, {k: -v for k, v in parsed["items_cost"].items()}, kind, report, note)

    # 经验（收获响应有 exp_inc；生产响应没有）
    if parsed["exp_inc"]:
        report.exp_inc = parsed["exp_inc"]
        owner = store.scalar_owner("total_exp")
        if owner is None:
            report.notes.append("快照里没有 total_exp 标量，经验没写进基础段")
        else:
            seg, value = owner
            mid = store.set_scalar(seg, "total_exp", int(value or 0) + parsed["exp_inc"],
                                   endpoint=endpoint, status="applied",
                                   note=f"工厂收获经验 +{parsed['exp_inc']}")
            report.mutations.append(mid)
        owner = store.scalar_owner("level_exp")
        if owner is not None:
            seg, value = owner
            report.mutations.append(store.set_scalar(
                seg, "level_exp", int(value or 0) + parsed["exp_inc"],
                endpoint=endpoint, status="applied", note=f"工厂收获等级经验 +{parsed['exp_inc']}"))

    report.applied = True
    report.ok = not report.errors
    return report


# ============================================================================
# 六、数据来源与 CLI
# ============================================================================

def open_store(db_path: Path):
    import lover_db

    return lover_db.Store(Path(db_path))


def player_level(store) -> int | None:
    owner = store.scalar_owner("level")
    return num(owner[1]) if owner else None


def print_factories(factories: list[Factory], *, store=None, level: int | None = None) -> None:
    total_ready = sum(len(f.ready) for f in factories)
    total_slots = sum(f.capacity for f in factories)
    total_used = sum(len(f.products) for f in factories)
    print(f"共 {len(factories)} 座工厂 ｜ 队列 {total_used}/{total_slots} ｜ 完工待收 {total_ready}")
    for factory in factories:
        print(f"· {factory.describe()}")
        for product in factory.products:
            left = product_left_ms(product)
            mark = "✔ 可收" if (left is not None and left <= 0) else human_ms(left)
            print(f"    product {product.get('product_id')} = "
                  f"{product_label(product.get('item_id'))} ｜ {mark}")
        if not factory.products:
            print("    （队列空）")
        if factory.free_slots:
            producible = factory_products(factory.item_id)
            affordable = []
            for item_id in producible:
                cfg = product_config(item_id)
                mats = "、".join(f"{product_label(m['id'])}×{m['count']}"
                                 for m in cfg["material"]) or "（无原料）"
                locked = level is not None and cfg.get("level_unlock") is not None \
                    and cfg["level_unlock"] > level
                tag = " ※未解锁" if locked else ""
                affordable.append(f"{cfg['name'] or item_id}#{item_id}"
                                  f"（{mats}，{human_ms((cfg['time_produce'] or 0) * 1000)}{tag}）")
            print(f"    空位 {factory.free_slots} 个，可排产：{'、'.join(affordable) or '—'}")


def apply_response_file(store, path: Path, *, kind: str | None = None,
                        force: bool = False) -> ApplyReport:
    """把一份落盘响应回写库（补账；按文件名/消息类型自动判收获/生产/取消）。"""
    import lover_db

    doc, _meta = lover_db.read_report(path)
    if kind is None:
        kinds = {num(m.get("msg_type")) for m in (doc.get("messages") or [])
                 if isinstance(m, dict)}
        kind = ("harvest" if MSG_FACTORY_HARVEST in kinds
                else "cancel" if MSG_FACTORY_CANCEL in kinds else "produce")
    source_prefix = {"harvest": SOURCE_HARVEST, "produce": SOURCE_PRODUCE,
                     "cancel": SOURCE_CANCEL}[kind]
    source = f"{source_prefix}:{path.stem}"
    if kind == "cancel":
        # 470 响应不回显 product_id —— 从落盘文件名的 tail 取（plan_cancel 的 stem 就是它）
        product_id = num(path.stem.rsplit("-", 1)[-1])
        return apply_factory_cancel_response(
            store, doc, product_id=product_id, source=source,
            note=f"补账 {path.name}", force=force)
    apply = (apply_factory_harvest_response if kind == "harvest"
             else apply_factory_produce_response)
    return apply(store, doc, source=source, note=f"补账 {path.name}", force=force)


def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    import lover_db
    import welove520 as viewer_mod

    parser = argparse.ArgumentParser(description="恋人空间 · 工厂收获/生产（默认只预演）")
    parser.add_argument("--list", action="store_true", help="只读：各工厂队列与可收/可排产")
    parser.add_argument("--refresh", action="store_true", help="先发一次 panorama 取最新快照")
    parser.add_argument("--all-ready", action="store_true", help="收获：所有工厂的完工产品")
    parser.add_argument("--cancel", action="store_true",
                        help="取消生产：与 --factory-id 搭配；--product-id 指定锅，"
                             "不给则取消该厂全部在产（完工的锅不该取消，该去收）")
    parser.add_argument("--factory-id", help="限定工厂实例 ID（收获/排产都用）")
    parser.add_argument("--product-id", action="append", default=[],
                        help="只收这些 product（默认收该厂全部完工；可重复）")
    parser.add_argument("--item-id", help="排产：要生产的产品 item_id（如 204014 红糖）")
    parser.add_argument("--send", action="store_true", help="真的发送（默认只预演）")
    parser.add_argument("--apply-response", type=Path, metavar="报文.txt",
                        help="离线补账：按落盘响应回写库（不发包）")
    parser.add_argument("--force", action="store_true", help="补账时忽略幂等键再应用一次")
    parser.add_argument("--db", type=Path, default=lover_db.DEFAULT_DB, help="库文件")
    parser.add_argument("--no-db", action="store_true", help="不回写数据库（只发包）")
    parser.add_argument("--token", help="access_token；省略则读环境变量或当前账号的 token（config/accounts.json）")
    parser.add_argument("--fv", help=f"fv 版本号（默认 {credentials.DEFAULT_FV}，非凭证）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--use-proxy", action="store_true")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    if args.apply_response is not None:
        store = None if args.no_db else open_store(args.db)
        try:
            report = apply_response_file(store, args.apply_response, force=args.force)
            for line in report.lines():
                print(line)
            print(report.summary())
            return 0 if report.ok else 1
        finally:
            if store is not None:
                store.close()

    store = None if args.no_db else open_store(args.db)
    try:
        if args.refresh and store is not None:
            import harvest_lover_crops as hv

            _rows, base_ms, _origin = hv.current_fields(
                store, refresh=True, token=args.token, fv=args.fv,
                timeout=args.timeout, use_proxy=args.use_proxy)
            print(f"已刷新快照（报文时刻 {base_ms}）")
        if store is None:
            raise SystemExit("✗ --no-db 模式没法从库读工厂现状（工厂操作必须回写库）；去掉 --no-db")
        factories = load_factories(store)
        level = player_level(store)
        if args.list or not (args.all_ready or args.factory_id or args.item_id or args.cancel):
            print_factories(factories, store=store, level=level)
            if not args.list:
                print("\n（这是只读清单；收获加 --send --all-ready，排产加 --send "
                      "--factory-id … --item-id …，取消加 --cancel --factory-id …）")
            return 0

        # ---- 取消生产 ----
        if args.cancel:
            if not args.factory_id:
                print("取消生产需要 --factory-id（--product-id 指定锅；不给则取消该厂全部在产）。")
                return 2
            factory = next((f for f in factories if f.id == int(args.factory_id)), None)
            if factory is None:
                print(f"✗ 当前快照里没有工厂 {args.factory_id}")
                return 2
            if args.product_id:
                wanted = {int(x) for x in args.product_id}
                targets = [p for p in factory.products
                           if int(num(p.get("product_id")) or 0) in wanted]
            else:
                targets = list(factory.growing)   # 默认只取消在产（完工的锅该去收获）
            if not targets:
                print("没有可取消的产品（在产列表为空或 product_id 对不上）。")
                return 2
            problems: list[str] = []
            for product in targets:
                problems += precheck_cancel(factory, product.get("product_id"))
            if problems:
                print("✗ 前置校验未通过（不会发出任何请求）：")
                for line in problems:
                    print("  - " + line)
                return 2
            print(f"共 {len(targets)} 锅 → {len(targets)} 条请求（一锅一条，取消退原料、进度作废）")
            batches = []
            for product in targets:
                batch = plan_cancel(factory, product.get("product_id"),
                                    token=args.token, fv=args.fv)
                verify_batch(batch, token=args.token, fv=args.fv)
                batches.append((product, batch))
                print(f"── {product_label(product.get('item_id'))} "
                      f"(product {product.get('product_id')})  ts={batch.ts}")
                print(f"   明文 d = {batch.signing_payload}")
                print("   " + batch.request_text.splitlines()[-1][:400])
            if not args.send:
                print("\n[预演] 未发送。确认无误后加 --send。")
                return 0
            ok = True
            for index, (product, batch) in enumerate(batches, 1):
                pid = int(num(product.get("product_id")) or 0)
                print(f"[{index}/{len(batches)}] 发送中…")
                _req, _resp, status, payload, _req_path, resp_path = send_batch(
                    batch, timeout=args.timeout, use_proxy=args.use_proxy)
                print(f"   HTTP {status} → {resp_path.name}")
                doc = json.loads(payload)
                if status != 200 or doc.get("result") != 1:
                    print(f"   ✗ 未被受理（result={doc.get('result')}）—— 已停止，不重试")
                    ok = False
                    break
                report = apply_factory_cancel_response(
                    store, doc, product_id=pid,
                    source=f"{SOURCE_CANCEL}:{batch.ts}",
                    note=f"{factory.name} #{factory.id}")
                for line in report.lines():
                    print("   " + line.strip())
                print("   " + report.summary())
                ok = ok and report.ok
            return 0 if ok else 1

        # ---- 收获 ----
        if args.all_ready or (args.factory_id and not args.item_id):
            wanted = int(args.factory_id) if args.factory_id else None
            targets, notes = select_ready(factories, factory_id=wanted)
            for line in notes:
                print("· " + line)
            if args.product_id:
                wanted_pids = {int(x) for x in args.product_id}
                for target in targets:
                    target.products = [p for p in target.products
                                       if int(num(p.get("product_id")) or 0) in wanted_pids]
                targets = [t for t in targets if t.products]
            if not targets:
                print("没有可收的完工产品。")
                return 2
            problems = precheck_harvest(targets, factories)
            if problems:
                print("✗ 前置校验未通过（不会发出任何请求）：")
                for line in problems:
                    print("  - " + line)
                return 2
            total = sum(len(t.ready) for t in targets)
            print(f"共 {total} 个完工产品 → {len(targets)} 条请求（按工厂分组）")
            batches = []
            for target in targets:
                batch = plan_harvest(target, token=args.token, fv=args.fv)
                verify_batch(batch, token=args.token, fv=args.fv)
                batches.append((target, batch))
                print(f"── {target.describe()}  ts={batch.ts}")
                print(f"   明文 d = {batch.signing_payload}")
                print("   " + batch.request_text.splitlines()[-1][:400])
            if not args.send:
                print("\n[预演] 未发送。确认无误后加 --send。")
                return 0
            ok = True
            for index, (target, batch) in enumerate(batches, 1):
                print(f"[{index}/{len(batches)}] 发送中…")
                _req, _resp, status, payload, req_path, resp_path = send_batch(
                    batch, timeout=args.timeout, use_proxy=args.use_proxy)
                print(f"   HTTP {status} → {resp_path.name}")
                doc = json.loads(payload)
                if status != 200 or doc.get("result") != 1:
                    code = doc.get("result") if isinstance(doc, dict) else None
                    hint = factory_result_note(code)
                    if int(code or 0) == 20104 and target.ready:
                        stale = [p.get("product_id") for p in target.ready]
                        removed = prune_stale_products(
                            store, factory_id=target.id, product_ids=stale,
                            reason=f"收割被拒 {code}（{hint or '产品已不在队列'}）")
                        print(f"   ⚠ {hint or '产品已不在队列'} —— 已清掉本地 {removed} 条过期记录")
                        ok = ok and removed >= 0
                        continue
                    print(f"   ✗ 未被受理（result={code}"
                          f"{'，' + hint if hint else ''}）—— 已停止，不重试")
                    ok = False
                    break
                report = apply_factory_harvest_response(
                    store, doc, source=f"{SOURCE_HARVEST}:{batch.ts}",
                    note=f"{target.name} #{target.id}")
                for line in report.lines():
                    print("   " + line.strip())
                print("   " + report.summary())
                ok = ok and report.ok
            return 0 if ok else 1

        # ---- 排产 ----
        if not args.factory_id or not args.item_id:
            print("排产需要 --factory-id 与 --item-id（收获用 --all-ready）。")
            return 2
        factory = next((f for f in factories if f.id == int(args.factory_id)), None)
        if factory is None:
            print(f"✗ 当前快照里没有工厂 {args.factory_id}")
            return 2
        item_id = int(args.item_id)
        problems = precheck_produce(factory, item_id, store=store, level=level)
        if problems:
            print("✗ 前置校验未通过（不会发出任何请求）：")
            for line in problems:
                print("  - " + line)
            return 2
        cfg = product_config(item_id)
        mats = "、".join(f"{product_label(m['id'])}×{m['count']}" for m in cfg["material"])
        print(f"排产：{factory.describe()} → {cfg['name'] or item_id}"
              f"（原料 {mats}，{human_ms((cfg['time_produce'] or 0) * 1000)}）")
        batch = plan_produce(factory, item_id, token=args.token, fv=args.fv)
        verify_batch(batch, token=args.token, fv=args.fv)
        print(f"── ts={batch.ts}")
        print(f"   明文 d = {batch.signing_payload}")
        print("   " + batch.request_text.splitlines()[-1][:400])
        if not args.send:
            print("\n[预演] 未发送。确认无误后加 --send。")
            return 0
        _req, _resp, status, payload, _req_path, resp_path = send_batch(
            batch, timeout=args.timeout, use_proxy=args.use_proxy)
        print(f"HTTP {status} → {resp_path.name}")
        doc = json.loads(payload)
        if status != 200 or doc.get("result") != 1:
            print(f"✗ 未被受理（result={doc.get('result')}）—— 不重试")
            return 1
        report = apply_factory_produce_response(
            store, doc, source=f"{SOURCE_PRODUCE}:{batch.ts}",
            note=f"{factory.name} #{factory.id}")
        for line in report.lines():
            print(line.strip())
        print(report.summary())
        return 0 if report.ok else 1
    finally:
        if store is not None:
            store.close()


# ============================================================================
# 七、离线自检（临时库 + 真实响应样本回放；不发包）
# ============================================================================

def selftest() -> int:
    """离线自检：临时库 + 从真实报文样本（21019/21033）回放回写，整条链路不发包。"""
    import tempfile

    import lover_db

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    # ---- 真实样本（Reqable #21019 / #21033，2026-10-16）----
    harvest_resp = {"result": 1, "messages": [
        {"op_time": 1792153721007, "exp_inc": 4, "msg_type": 103,
         "farm_id": "985100000000001"},
        {"warehouses": [{"category": 2, "items_inc": [{"item_id": 204014, "count": 1}]}],
         "op_time": 1792153721007, "msg_type": 102, "farm_id": "985100000000001"},
        {"factory_id": 9461375506, "temp_capacity_end_times": [],
         "product_ids": [15816360912], "op_time": 1792153721007, "msg_type": 10}]}
    produce_resp = {"result": 1, "messages": [
        {"product_item_id": 204014, "produce_status": 0, "op_time": 1792153723810,
         "products": [{"left_time": 1199985, "doubleCollect": 0, "item_id": 204014,
                       "onBoardIndex": 0, "product_id": 15816503995, "onBoard": 0,
                       "time": 1792153723793, "produce_start_time": 1792153723795}],
         "factory_id": 9461375506, "temp_capacity_end_times": [], "product_id": 0,
         "board_quantity": 0, "msg_type": 9},
        {"warehouses": [{"items_cost": [{"item_id": 201004, "count": 1}], "category": 1}],
         "op_time": 1792153723810, "msg_type": 102, "farm_id": "985100000000001"}]}
    cancel_resp = {"result": 1, "messages": [
        {"product_item_id": 204001, "produce_status": 0, "op_time": 1792155781444,
         "products": [], "factory_id": 9362689916, "temp_capacity_end_times": [],
         "product_id": 0, "board_quantity": 0, "msg_type": 470},
        {"warehouses": [{"category": 1, "items_inc": [{"item_id": 201001, "count": 3}]}],
         "op_time": 1792155781444, "msg_type": 102, "farm_id": "985100000000001"}]}

    # ---- 配置表 ----
    cfg = product_config(204014)
    check("配置表：红糖 204014 原料 = 甘蔗 201004×1（与响应 items_cost 一致）",
          cfg["material"] == [{"id": 201004, "count": 1}], str(cfg["material"]))
    check("配置表：红糖 time_produce=1200s（与响应 left_time≈1199985ms 一致）",
          cfg["time_produce"] == 1200, str(cfg["time_produce"]))
    check("配置表：红糖 exp=4（与收获响应 exp_inc 一致）", cfg["exp"] == 4, str(cfg["exp"]))
    check("配置表：制糖厂 105005 能产 204014",
          204014 in factory_products(105005), str(factory_products(105005)))

    # ---- 临时库：真实报文当底子 ----
    import welove520 as viewer_mod

    source = viewer_mod.resolve_source(None)
    base_doc, meta = lover_db.read_report(source)
    tmp = Path(tempfile.mkdtemp(prefix="factory_lover_selftest_"))
    try:
        store = lover_db.Store(tmp / "factory.sqlite3")
        store.save_snapshot(base_doc, meta, source="selftest", kind="selftest")

        factories = load_factories(store)
        check("能从库里读出工厂", bool(factories), str(len(factories)))
        sugar = next((f for f in factories if f.item_id == 105005), None)
        check("快照里有制糖厂 105005", sugar is not None,
              str([(f.item_id, len(f.products)) for f in factories]))

        # ---- 收获回写：真实响应样本 ----
        if sugar is not None:
            if not any(int(p.get("product_id") or 0) == 15816360912 for p in sugar.products):
                # 自检快照里可能已经收过了：先把队列造成「有这锅完工产品」的状态
                store.add_row("farm_factory_product",
                              {"product_id": 15816360912, "id": sugar.id},
                              {"factory_id": sugar.id, "factory_item_id": sugar.item_id,
                               "item_id": 204014, "left_time": -1,
                               "produce_start_time": 1792138915915,
                               "doubleCollect": 0, "onBoardIndex": 0, "onBoard": 0,
                               "time": 1792137717415},
                              endpoint="selftest", note="自检：造成完工待收")
            before_count = warehouse_count(store, 204014, category=2)
            exp_before = store.scalar_owner("total_exp")
            report = apply_factory_harvest_response(
                store, harvest_resp, source="factory-harvest:1792153721007")
            check("收获回写：成功且 applied", report.ok and report.applied, report.summary())
            check("收获回写：product 15816360912 出队（业务行删除）",
                  not store.table_rows("farm_factory_product",
                                       where={"product_id": 15816360912}))
            check("收获回写：归档 products[] 同步摘除",
                  not any(int(p.get("product_id") or 0) == 15816360912
                          for f in load_factories(store) if f.id == sugar.id
                          for p in f.products))
            after_count = warehouse_count(store, 204014, category=2)
            check("收获回写：仓库 category=2 红糖 +1",
                  after_count == (before_count or 0) + 1,
                  f"{before_count} → {after_count}")
            check("收获回写：经验 +4",
                  exp_before is None or int(store.scalar_owner("total_exp")[1])
                  == int(exp_before[1]) + 4)
            check("收获回写：流水 1 条（幂等键带 :product_id）",
                  len(store.factory_log(kind="harvest", limit=10)) == 1)
            again = apply_factory_harvest_response(
                store, harvest_resp, source="factory-harvest:1792153721007")
            check("收获回写：同一份响应重复补账被幂等键挡住",
                  not again.ok and "已经补过账" in "".join(again.errors), again.summary())
        else:
            check("自检快照里有制糖厂（收获回写）", False)

        # ---- 排产回写：真实响应样本 ----
        sugar2 = next((f for f in load_factories(store) if f.item_id == 105005), None)
        if sugar2 is not None:
            cane_before = warehouse_count(store, 201004, category=1)
            slots_before = sugar2.free_slots
            report = apply_factory_produce_response(
                store, produce_resp, source="factory-produce:1792153723810")
            check("排产回写：成功且 applied", report.ok and report.applied, report.summary())
            row = store.table_rows("farm_factory_product",
                                   where={"product_id": 15816503995}, internal=True)
            check("排产回写：product 15816503995 入队且 left_time=1199985",
                  bool(row) and int(row[0]["left_time"]) == 1199985
                  and int(row[0]["item_id"]) == 204014, str(row[:1]))
            check("排产回写：非列字段 doubleCollect/onBoard 落在 extra（同构）",
                  bool(row) and row[0].get("doubleCollect") == 0 and "onBoard" in row[0])
            check("排产回写：归档 products[] 同步多了一条",
                  any(int(p.get("product_id") or 0) == 15816503995
                      for f in load_factories(store) if f.item_id == 105005
                      for p in f.products))
            cane_after = warehouse_count(store, 201004, category=1)
            check("排产回写：扣原料 甘蔗×1",
                  cane_before is None or cane_after == cane_before - 1,
                  f"{cane_before} → {cane_after}")
            check("排产回写：槽位占用 +1",
                  next((f for f in load_factories(store) if f.id == sugar2.id),
                       sugar2).free_slots == slots_before - 1 if slots_before else True,
                  f"{slots_before} → "
                  f"{next((f for f in load_factories(store) if f.id == sugar2.id), sugar2).free_slots}")
            check("排产回写：流水 1 条（produce，含 material_cost）",
                  any(r.get("kind") == "produce" and r.get("material_cost")
                      for r in store.factory_log(limit=10)))

            # ---- 反例（2026-10-17 用户报「糕点铺一直显示一个玉米松饼待收」）----
            # msg_type 9 的 products[] 可能回显**整座厂的队列**，里面混着 left_time=-1
            # 的已完工锅。以前逐条写回，等于凭空造出一锅「永远收不掉的待收」。
            ghost_resp = {"result": 1, "messages": [
                {"product_item_id": 204014, "produce_status": 0, "op_time": 1792153723811,
                 "products": [
                     {"left_time": -1, "item_id": 204014, "product_id": 15816509999,
                      "produce_start_time": 1792153000000, "time": 1792153000000},
                     {"left_time": 1199985, "item_id": 204014, "product_id": 15816507777,
                      "produce_start_time": 1792153723795, "time": 1792153723793,
                      "doubleCollect": 0, "onBoard": 0, "onBoardIndex": 0}],
                 "factory_id": 9461375506, "temp_capacity_end_times": [],
                 "product_id": 0, "board_quantity": 0, "msg_type": 9},
                {"warehouses": [{"items_cost": [{"item_id": 201004, "count": 1}], "category": 1}],
                 "op_time": 1792153723811, "msg_type": 102, "farm_id": "985100000000001"}]}
            # 「待收数」要按**响应那一刻**数：这份响应的 op_time 是 10-16，而自检跑在
            # 今天 —— 用「现在」数，回写进去的那锅当然早就该出锅了，那不是多出的待收。
            ghost_t = 1792153723811
            ready_at = lambda: sum(len(f.ready)  # noqa: E731
                                   for f in load_factories(store, now_ms=ghost_t))
            ready_before = ready_at()
            ghost = apply_factory_produce_response(store, ghost_resp,
                                                   source="factory-produce:ghost")
            check("排产回写：回显里的完工锅（left_time=-1）不进队列（不造假待收）",
                  ghost.ok
                  and not store.table_rows("farm_factory_product",
                                           where={"product_id": 15816509999})
                  and any("已完工" in n for n in ghost.notes), ghost.summary())
            check("排产回写：同一份回显里真正的在产锅照常入队",
                  bool(store.table_rows("farm_factory_product",
                                        where={"product_id": 15816507777})))
            check("排产回写：完工锅没让待收数变多",
                  ready_at() == ready_before,
                  f"{ready_before} → {ready_at()}")
            only_ghost = {"result": 1, "messages": [
                {"op_time": 1792153723812, "msg_type": 9, "factory_id": 9461375506,
                 "products": [{"left_time": -1, "item_id": 204014,
                               "product_id": 15816508888,
                               "produce_start_time": 1792153000000}]}]}
            bad = apply_factory_produce_response(store, only_ghost,
                                                 source="factory-produce:ghost-only")
            check("排产回写：响应里连一锅在产都没有 → 拒绝回写",
                  not bad.ok and "没有「在产」的新锅" in "".join(bad.errors), bad.summary())
            check("排产回写：「待收」判定把缺字段当在产（不是完工）",
                  not is_ready_product({"product_id": 1, "item_id": 204014})
                  and is_ready_product({"product_id": 2, "item_id": 204014, "left_time": -1})
                  and not is_ready_product({"product_id": 3, "item_id": 204014,
                                            "left_time": 60000}))

            # ---- 口径钉子（2026-10-17 用户报「库存监控自动生产/自动出售无效」）----
            # 库里 left_time 是**写入那一刻**的剩余量，不会自己走：不按墙钟扣，早该
            # 出炉的锅永远显示在产 → 自动收工厂一轮轮空转、自动补产永远觉得「在产够」。
            T = 1793000000000                       # 任意固定「现在」，与真实时钟解耦
            RID = 204014                            # 红糖，1200 秒一锅
            stale_pos = {"item_id": RID, "left_time": 597697,
                         "produce_start_time": T - 3_000_000}     # 50 分钟前就开工了
            check("工厂完工口径：left_time>0 但墙钟早过 → 算完工（自动收不再空转）",
                  is_ready_product(stale_pos, now_ms=T),
                  str(product_left_ms(stale_pos, now_ms=T)))
            check("工厂完工口径：同一锅才开工 2 分钟 → 不算完工（不白发请求）",
                  not is_ready_product({**stale_pos, "produce_start_time": T - 120_000},
                                       now_ms=T))
            check("工厂完工口径：left_time=-1 是服务端盖的「完工」章，时钟说在产也算完工",
                  is_ready_product({"item_id": RID, "left_time": -1,
                                    "produce_start_time": T - 60_000}, now_ms=T))
            # ---- 2026-11-19：`left_time<=0` 的「完工章」比真实完工**早 1~3.5 分钟** ----
            # 真库取证（`factory-harvest` 吃 20009 的那几发）：left=-1 时
            # `start + time_produce` 还差 74 / 115 / 201 / 217 秒才到点，照章就收 → 被拒。
            just_short = {"item_id": RID, "left_time": -1,
                          "produce_start_time": T + 120_000 - 1_200_000}   # 还差 2 分钟到点
            check("完工章护栏：left=-1 但绝对完工时刻还差 2 分钟 → **不算完工**（别再吃 20009）",
                  not is_ready_product(just_short, now_ms=T)
                  and product_left_ms(just_short, now_ms=T) == 120_000,
                  str(product_left_ms(just_short, now_ms=T)))
            past_due = {"item_id": RID, "left_time": -1,
                        "produce_start_time": T - 30_000 - 1_200_000}     # 已经过了 30 秒
            check("完工章护栏：绝对时刻也过了 → 立刻算完工（不拖这一轮）",
                  is_ready_product(past_due, now_ms=T),
                  str(product_left_ms(past_due, now_ms=T)))
            far_future = {"item_id": RID, "left_time": -1,
                          "produce_start_time": T + 3 * 3600_000 - 1_200_000}  # 差 3 小时
            check("完工章护栏：绝对时刻差太远（start 是上一锅的）→ 仍听服务端的章",
                  is_ready_product(far_future, now_ms=T),
                  str(product_left_ms(far_future, now_ms=T)))
            check("完工章护栏：没有 produce_start_time → 听服务端的章",
                  is_ready_product({"item_id": RID, "left_time": -1}, now_ms=T))
            second = {"item_id": RID, "left_time": 1197697,
                      "produce_start_time": T + 597697}           # 队列第二锅：未来开工
            check("队列第二锅按未来开工时刻算剩余（597697+1200000）",
                  product_left_ms(second, now_ms=T) == 597697 + 1_200_000,
                  str(product_left_ms(second, now_ms=T)))
            check("回写兜底：响应没下发 produce_start_time → 按 op_time+(left−时长) 反推",
                  produce_start_ms({"left_time": 597697}, RID, T) == T + 597697 - 1_200_000,
                  str(produce_start_ms({"left_time": 597697}, RID, T)))
            check("回写兜底：响应下发了就用它（不当成缺字段覆盖掉）",
                  produce_start_ms({"left_time": 597697, "produce_start_time": 12345},
                                   RID, T) == 12345)

            # 选厂（select_ready 走 is_ready_product）与前置校验（precheck_harvest）
            # 必须是同一把尺子 —— 以前一个用绝对时刻、一个读 left_time，于是
            # 「选出了这锅、又说不许收」，每一轮都在自己跟自己打架，一枪不发。
            stale_fac = Factory(row={"id": 424242, "item_id": 105005, "capacity": 3},
                                products=[dict(stale_pos, product_id=4242)], now_ms=T)
            picked_now, _notes = select_ready([stale_fac], factory_id=424242)
            check("选厂与前置校验同口径：选出来的锅不会被 precheck 说「还在生产中」",
                  len(picked_now) == 1 and precheck_harvest(picked_now, [stale_fac],
                                                            now_ms=T) == [],
                  str(precheck_harvest(picked_now, [stale_fac], now_ms=T)))
            # ---- 2026-11-19：收到 20009 之后「到点前别再收」----
            held_list = [{"product_id": 88001, "item_id": RID, "left_time": -1,
                          "produce_start_time": T + 90_000 - 1_200_000}]   # 还差 90 秒
            hold_harvest(store, held_list, now_ms=T)
            got = harvest_hold(store, now_ms=T)
            check("20009 记账：这锅被按住，且按住时长 ≈ 算出来的完工时刻 + 10 秒",
              got.get(88001) == T + 90_000 + 10_000, str(got))
            check("被按住的锅不算完工（到点前预演挑不出它，不会再打一发）",
                  not is_ready_product(dict(held_list[0], _hold_until=got[88001]), now_ms=T))
            check("按住到期后照常算完工",
                  is_ready_product(dict(held_list[0], _hold_until=got[88001]),
                                   now_ms=T + 120_000))
            check("按住清单过期自动失效（不会永久按住）",
                  not harvest_hold(store, now_ms=T + 10 * 60_000),
                  str(harvest_hold(store, now_ms=T + 10 * 60_000)))
            hold_harvest(store, [{"product_id": 88002, "item_id": RID}], now_ms=T)
            check("没有 produce_start_time → 按住 2 分钟（有下限，太短压不住）",
                  120_000 <= harvest_hold(store, now_ms=T).get(88002, 0) - T <= 120_000,
                  str(harvest_hold(store, now_ms=T)))
            store.set_meta("factory.harvest.hold", "不是 JSON")
            check("按住清单坏了当空（不影响收货）", harvest_hold(store, now_ms=T) == {})
            store.set_meta("factory.harvest.hold", "")

            check("前置校验：真在产的锅照样拦（不许收）",
                  bool(precheck_harvest(
                      [Factory(row={"id": 424242, "item_id": 105005, "capacity": 3},
                               products=[{"product_id": 4243, "item_id": RID,
                                          "produce_start_time": T - 60_000}], now_ms=T)],
                      [Factory(row={"id": 424242, "item_id": 105005, "capacity": 3},
                               products=[{"product_id": 4243, "item_id": RID,
                                          "produce_start_time": T - 60_000}], now_ms=T)],
                      now_ms=T)))
        else:
            check("自检快照里有制糖厂（排产回写）", False)

        # ---- 取消回写：真实响应样本（#21060）----
        # 470 响应不回显 product_id：回写的锚点是**请求里的 product_id**（调用方传入）
        bakery = next((f for f in load_factories(store)
                       if 204001 in factory_products(f.item_id)), None)
        if bakery is not None:
            if not any(int(p.get("product_id") or 0) == 15816526452 for p in bakery.products):
                store.add_row("farm_factory_product",
                              {"product_id": 15816526452, "id": bakery.id},
                              {"factory_id": bakery.id, "factory_item_id": bakery.item_id,
                               "item_id": 204001, "left_time": 1100000,
                               "produce_start_time": 1792154581444,
                               "doubleCollect": 0, "onBoardIndex": 0, "onBoard": 0,
                               "time": 1792154581442},
                              endpoint="selftest", note="自检：造成在产一锅面包")
                bakery = next(f for f in load_factories(store) if f.id == bakery.id)
            # plan_cancel：与 #21060 参数同构（factory_id + product_id + item_id=产品自身）
            batch = plan_cancel(bakery, 15816526452, token="selftest-token", fv="3091")
            verify_batch(batch, token="selftest-token", fv="3091")
            check("plan_cancel：参数与抓包 #21060 同构（factory_id/product_id/item_id）",
                  "factory_id=" in batch.body and "product_id=15816526452" in batch.body
                  and "item_id=204001" in batch.body, batch.body[:160])
            check("plan_cancel：stem 落盘名带 factory-cancel 前缀与 product_id",
                  batch.stem == f"factory-cancel-{batch.ts}-15816526452", batch.stem)
            wheat_before = warehouse_count(store, 201001, category=1)
            report = apply_factory_cancel_response(
                store, cancel_resp, product_id=15816526452,
                source="factory-cancel:1792155781444")
            check("取消回写：成功且 applied", report.ok and report.applied, report.summary())
            check("取消回写：product 15816526452 出队（业务行删除）",
                  not store.table_rows("farm_factory_product",
                                       where={"product_id": 15816526452}))
            check("取消回写：归档 products[] 同步摘除",
                  not any(int(p.get("product_id") or 0) == 15816526452
                          for f in load_factories(store) if f.id == bakery.id
                          for p in f.products))
            wheat_after = warehouse_count(store, 201001, category=1)
            check("取消回写：原料按响应退还 小麦201001 +3",
                  wheat_after == (wheat_before or 0) + 3, f"{wheat_before} → {wheat_after}")
            check("取消回写：流水 kind=cancel 且 material_cost 记了退款",
                  any(r.get("kind") == "cancel" and "201001" in str(r.get("material_cost"))
                      for r in store.factory_log(limit=10)),
                  str([r.get("kind") for r in store.factory_log(limit=10)]))
            check("取消回写：不发经验（取消响应没有 exp_inc）",
                  report.exp_inc == 0)
            again = apply_factory_cancel_response(
                store, cancel_resp, product_id=15816526452,
                source="factory-cancel:1792155781444")
            check("取消回写：同一份响应重复补账被幂等键挡住",
                  not again.ok and "已经补过账" in "".join(again.errors), again.summary())
        else:
            check("自检快照里有能产 204001 的工厂（取消回写）", False)

        # ---- 取消的前置校验拒绝路径 ----
        if bakery is not None:
            problems = precheck_cancel(bakery, 99999999999)
            check("前置校验：取消不在队列里的 product → 拒绝",
                  any("不在" in p for p in problems), str(problems[:1]))

        # ---- 前置校验的拒绝路径 ----
        if sugar2 is not None:
            problems = precheck_produce(sugar2, 204001, store=store)   # 面包不是制糖厂的
            check("前置校验：排不属于这座工厂的产品 → 拒绝",
                  any("不是" in p for p in problems), str(problems[:1]))
            full = Factory(row={**sugar2.row, "capacity": len(sugar2.products)},
                           products=list(sugar2.products))
            problems = precheck_produce(full, 204014, store=store)
            check("前置校验：队列已满 → 拒绝",
                  any("队列已满" in p for p in problems), str(problems[:1]))
            broke = Factory(row=dict(sugar2.row), products=[])
            store.update_row("farm_warehouse_item", {"category": 1, "item_id": 201004},
                             {"count": 0}, endpoint="selftest", status="applied",
                             note="自检：把甘蔗清零")
            problems = precheck_produce(broke, 204014, store=store)
            check("前置校验：原料不够 → 拒绝",
                  any("原料不够" in p for p in problems), str(problems[:1]))

        # ---- plan/verify 的本地自洽（不发包）----
        try:
            empty_factory = Factory(row={**sugar2.row}, products=[]) if sugar2 else None
            if empty_factory is not None:
                plan_harvest(empty_factory, token="selftest-token", fv="3091")
                check("plan_harvest：没有完工产品 → 明确报错", False)
        except SystemExit as exc:
            check("plan_harvest：没有完工产品 → 明确报错", "没有完工产品" in str(exc), str(exc))
        if sugar2 is not None and sugar2.products:
            batch = plan_produce(sugar2, 204014, token="selftest-token", fv="3091")
            verify_batch(batch, token="selftest-token", fv="3091")
            check("plan_produce：body 是抓包同构的 k=v（含 factory_id/item_id/ts/sig）",
                  all(k in batch.body for k in ("factory_id=", "item_id=", "ts=", "sig=")),
                  batch.body[:120])
            check("plan_produce：请求原文里 token 已打码",
                  "selftest-token" not in batch.request_text)
            check("plan_produce：stem 落盘名带 factory-produce 前缀",
                  batch.stem.startswith("factory-produce-"), batch.stem)
        if sugar2 is not None and sugar2.ready:
            batch = plan_harvest(sugar2, token="selftest-token", fv="3091")
            verify_batch(batch, token="selftest-token", fv="3091")
            check("plan_harvest：参数与抓包 #21019 同构（rainbow_coin=0 + undefined 字面量）",
                  "rainbow_coin=0" in batch.body
                  and "rainbow_discount_item=undefined" in batch.body, batch.body[:200])

        # ---- 收割被拒 20104 → 本地清掉幽灵产品（2026-10-17 实锤：玉米松饼在游戏里收了，
        #      本地旧快照还留着，收割被服务端回「请先添加产品」）----
        check("20104 有语义（请先添加产品）",
              "产品已不在队列" in factory_result_note(20104), factory_result_note(20104))
        check("不认识的码不瞎解释", factory_result_note(99999) == "")
        before_stale = store.table_rows("farm_factory_product")
        stale_ids = [int(row["product_id"]) for row in before_stale
                     if is_ready_product(row)][:1]
        if stale_ids:
            removed = prune_stale_products(store, factory_id=9362689916,
                                           product_ids=stale_ids,
                                           reason="自检：20104 幽灵产品")
            after_stale = store.table_rows("farm_factory_product")
            check("prune_stale_products：清掉了指定幽灵产品",
                  removed == len(stale_ids)
                  and all(int(r["product_id"]) not in stale_ids for r in after_stale),
                  f"removed={removed}, 剩余={[r['product_id'] for r in after_stale]}")
            check("prune_stale_products：归档 JSON 与业务表同构（删行也摘掉了父数组那条）",
                  all(int(r["product_id"]) not in stale_ids
                      for r in store.table_rows("farm_factory_product")),
                  "ok")
            again = prune_stale_products(store, factory_id=9362689916,
                                         product_ids=stale_ids, reason="再删一次")
            check("prune_stale_products：幂等（重复删不报错、不误删别的）",
                  again == 0, str(again))

        store.close()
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

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 源文件 {Path(source).name}")
    for line in failures:
        print("  ✗ " + line)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
