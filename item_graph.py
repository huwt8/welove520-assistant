#!/usr/bin/env python3
"""物品谱系：一件东西**从哪来、到哪去、缺了它该先动哪一步**。

为什么需要它
------------
农场里的物品来源已经不是「种出来的」一种了（2026-10-19 用户原话：
「物品会有多样化的来源和用途，分析应该怎么做」）。同样是「仓库里没有」：

    小麦 201001     种植（农田 2 分钟）        → 补种
    牛奶 202002     养殖（奶牛 1 小时/瓶）     → 等动物到点收，种不出来
    蜂糖 211001     养蜂（蜂箱 16 小时/份）    → 蜂箱里 3 只蜜蜂在产，种不出来
    奶油 204010     工厂（乳品厂 20 分钟/份）  → 排产；原料是牛奶
    苹果 205001     果树（106001，16 小时）    → 树在产，等收
    拉面 304001     厨房（10 小麦 + 8 玉米）   → 厨房做
    鲢鱼 301001     钓鱼                       → 鱼饵/垂钓
    白色凉亭 401001 建造（要 3 种建材各 57）   → 不是生产，是建造

只按「有配方 / 没配方」二分，必然会把「牛奶」判成「工厂做不了」，
把「奶油」判成「缺牛奶」却说不清牛奶要等多久。所以这里建一张**有向图**：

    生产者（producer）：物品 ← 谁、多久、吃什么料、产几个
    消费者（consumer）：物品 → 谁要它、要几个（配方 / 饲料 / 建造 / 订单）

有了这张图，三件事就有统一答案：
1. **缺了怎么补**：`producers()` 给出产线；产线原料再递归，就是**整链耗时**；
2. **该不该卖/该不该留**：`consumers()` 里挂着订单或下游配方，就别急着清仓；
3. **排查「为什么没生产」**：把链条打成一行 `奶油 ← 牛奶 ← 奶牛`，
   一眼看出卡在工厂还是养殖 —— 而不是一句「补货通道不管它」。

口径
----
* **只读配置表 + 传入的库存/订单**，不读库、不发包、不 import `store_policy`
  （避免循环依赖：`store_policy` 会反过来调本模块）；
* 名称一律走 `catalog`；认不出的 id 原样显示 `#id`，不猜；
* 时间单位统一**秒**（配置表 `time_produce` 就是秒：小麦 120 = 2 分钟，牛奶 3600 = 1 小时）。
"""

from __future__ import annotations

import sys
from collections import defaultdict
from dataclasses import dataclass, field

import catalog

# --------------------------------------------------------------------------- 来源分类

KIND_CROP = "crop"          # 农田种植
KIND_TREE = "tree"          # 果树/花丛（建筑 106xxx）
KIND_ANIMAL = "animal"      # 养殖（动物 104xxx，住畜栏 103xxx）
KIND_HIVE = "hive"          # 养蜂（蜂箱 107xxx 里的蜜蜂 104010）
KIND_FACTORY = "factory"    # 工厂（建筑 105xxx）
KIND_KITCHEN = "kitchen"    # 厨房（category 5）
KIND_FISH = "fish"          # 钓鱼（category 6）
KIND_BUILD = "build"        # 建造（category 8 / 装饰）
KIND_SHOP = "shop"          # 商店/活动（配置表没有生产配方）
KIND_OTHER = "other"

KIND_LABELS = {
    KIND_CROP: "种植",
    KIND_TREE: "果树",
    KIND_ANIMAL: "养殖",
    KIND_HIVE: "养蜂",
    KIND_FACTORY: "工厂",
    KIND_KITCHEN: "厨房",
    KIND_FISH: "钓鱼",
    KIND_BUILD: "建造",
    KIND_SHOP: "商店/活动",
    KIND_OTHER: "未知",
}

#: 消费者种类
USE_RECIPE = "recipe"
USE_FEED = "feed"
USE_BUILD = "build"
USE_ORDER = "order"

USE_LABELS = {USE_RECIPE: "配方", USE_FEED: "饲料", USE_BUILD: "建造", USE_ORDER: "订单"}


@dataclass(frozen=True)
class Producer:
    """一条产出这条物品的产线。"""

    kind: str
    name: str                    # 奶牛 / 乳品厂 / 农田 / 厨房
    building_id: int = 0         # 建筑/动物 id（农田为 0）
    seconds: int = 0             # 一份的耗时（秒）
    yields: int = 1              # 一次产几个
    materials: tuple[tuple[int, int], ...] = ()   # ((原料 id, 几个), …)
    level: int = 0

    def describe(self) -> str:
        bits = [f"{KIND_LABELS.get(self.kind, self.kind)}·{self.name}"]
        if self.seconds:
            bits.append(f"{human_time(self.seconds)}/份")
        if self.yields > 1:
            bits.append(f"产 {self.yields}")
        if self.materials:
            bits.append("配料 " + "、".join(f"{name_of(mid)}×{cnt}"
                                            for mid, cnt in self.materials))
        return " ｜ ".join(bits)


@dataclass(frozen=True)
class Consumer:
    """一个「要这件东西」的下游。"""

    item_id: int                 # 消费者的 id（产物 / 建筑 / 动物）
    name: str
    count: int
    kind: str                    # recipe / feed / build / order

    def describe(self) -> str:
        if self.kind == USE_ORDER:
            return f"订单要 {self.count}"
        return f"{USE_LABELS.get(self.kind, self.kind)}：{self.name}×{self.count}"


# --------------------------------------------------------------------------- 名称/时间

def name_of(item_id: object) -> str:
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(item_id)
    try:
        name = catalog.get_catalog().name(iid)
    except Exception:  # noqa: BLE001 —— 名称失败不能影响分析
        name = ""
    return name or f"#{iid}"


def human_time(seconds: object) -> str:
    """秒 → 人话（`2 分钟` / `1 小时 5 分` / `1 天 4 小时`）。"""
    try:
        value = int(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "即时"
    if value < 60:
        return f"{value} 秒"
    minutes, sec = divmod(value, 60)
    if minutes < 60:
        return f"{minutes} 分钟" + (f" {sec} 秒" if sec else "")
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时" + (f" {minutes} 分" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days} 天" + (f" {hours} 小时" if hours else "")


# --------------------------------------------------------------------------- 索引

#: `{item_id: [Producer, …]}` 与 `{item_id: [Consumer, …]}`
_INDEX: tuple[dict[int, list[Producer]], dict[int, list[Consumer]]] | None = None

#: `({产物 id: 物种 id}, {物种 id: (栏 id, 栏名)})`（见 `_animal_index`）
_ANIMAL_INDEX: tuple[dict[int, int], dict[int, tuple[int, str]]] | None = None


def _materials(raw: dict) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for material in (raw.get("material") or []):
        if not isinstance(material, dict):
            continue
        try:
            mid = int(material.get("id"))
        except (TypeError, ValueError):
            continue
        try:
            count = int(material.get("count") or 1)
        except (TypeError, ValueError):
            count = 1
        out.append((mid, max(1, count)))
    return tuple(out)


#: 「栏」的 building type：103 = 畜栏（鸡舍/牛舍…），107 = 蜂箱。
#: 两者的 `animal_item_id` 都指向**物种**（104xxx），只是装的东西不同。
HABITAT_TYPES = (103, 107)


def _building_kind(building_id: int, cat) -> str:
    """建筑 id → 产线种类：106=果树/花丛，105=工厂，104=动物，107=蜂箱，103=畜栏。"""
    entry = cat.entry(building_id) or {}
    raw = entry.get("raw_config") or {}
    btype = raw.get("type")
    if btype == 106:
        return KIND_TREE
    if btype == 104:
        return KIND_ANIMAL
    if btype == 107:
        return KIND_HIVE
    if btype == 103:
        return KIND_ANIMAL
    if btype == 105:
        return KIND_FACTORY
    return KIND_FACTORY


def _animal_index(cat) -> tuple[dict[int, int], dict[int, tuple[int, str]]]:
    """`({产物 id: 物种 id}, {物种 id: (栏 id, 栏名)})`。

    `animal_item_id` 这个字段**两个方向都用**，别混：

        鸡舍 103001 ──animal_item_id──▶ 104001 母鸡 ──animal_item_id──▶ 202001 鸡蛋
        蜂箱 107001 ──animal_item_id──▶ 104010 蜜蜂 ──animal_item_id──▶ 211001 蜂糖

    物种（`type=104`）上的值指的是**产物**；栏（`103`/`107`）上的值指的是**物种**。
    产物侧的 `animal_id` 只覆盖了一部分（蜂糖 211001 就没这个字段），所以从物种
    反着建一张表，漏的那几条才补得上 —— 而不是拿 `category` 去猜（`category=1`
    是**谷仓品类**：小麦和蜂糖都算，拿它当「农田」会把蜂糖指去补种）。
    """
    global _ANIMAL_INDEX
    if _ANIMAL_INDEX is not None:
        return _ANIMAL_INDEX
    products: dict[int, int] = {}
    habitats: dict[int, tuple[int, str]] = {}
    for building_id, entry in (cat.buildings or {}).items():
        raw = entry.get("raw_config") or {}
        try:
            btype = int(raw.get("type") or 0)
            linked = int(raw.get("animal_item_id") or 0)
            bid = int(building_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not linked:
            continue
        if btype == 104:
            products.setdefault(linked, bid)
        elif btype in HABITAT_TYPES:
            habitats.setdefault(linked, (bid, entry.get("display_name") or name_of(bid)))
    _ANIMAL_INDEX = (products, habitats)
    return _ANIMAL_INDEX


def _producers_of(item_id: int, raw: dict, entry: dict, cat) -> list[Producer]:
    """一件物品的所有产线（可能多条：不同建筑都能做同一件）。"""
    materials = _materials(raw)
    try:
        seconds = int(raw.get("time_produce") or 0)
    except (TypeError, ValueError):
        seconds = 0
    try:
        yields = max(1, int(raw.get("quantity") or 1))
    except (TypeError, ValueError):
        yields = 1
    level = int(raw.get("level_unlock") or 0)

    out: list[Producer] = []

    animal_id = raw.get("animal_id")
    if animal_id:
        try:
            aid = int(animal_id)
        except (TypeError, ValueError):
            aid = 0
        out.append(Producer(KIND_ANIMAL, name_of(aid), aid, seconds, yields,
                            materials, level))

    for produced in (entry.get("produced_by") or []):
        if not isinstance(produced, dict):
            continue
        try:
            bid = int(produced.get("building_id"))
        except (TypeError, ValueError):
            continue
        kind = _building_kind(bid, cat)
        name = str(produced.get("building_name") or "") or name_of(bid)
        out.append(Producer(kind, name, bid, seconds, yields, materials, level))

    if out:
        return out

    # 产物侧没写 `animal_id` 的（蜂糖 211001）：顺着「物种 → 它住哪个栏/蜂箱」补
    # 一条产线。**必须排在 category 兜底之前** —— `category=1` 是谷仓品类，既含
    # 小麦（农田种的）也含蜂糖（蜂箱产的），拿它当「农田」会让人去补种。
    product_map, habitats = _animal_index(cat)
    species = product_map.get(item_id)
    if species:
        house = habitats.get(species)
        if house:
            hid, hname = house
            out.append(Producer(_building_kind(hid, cat), hname, hid,
                                seconds, yields, materials, level))
        else:
            out.append(Producer(KIND_ANIMAL, name_of(species), species,
                                seconds, yields, materials, level))
        return out

    category = raw.get("category")
    if category == 1:
        # 谷仓品类：能种的东西。没有 produced_by 的（小麦/玉米…）就是农田
        out.append(Producer(KIND_CROP, "农田", 0, seconds, yields, (), level))
    elif category == 5:
        out.append(Producer(KIND_KITCHEN, "厨房", 0, seconds, yields, materials, level))
    elif category == 6:
        out.append(Producer(KIND_FISH, "钓鱼", 0, seconds, yields, materials, level))
    elif category == 8:
        out.append(Producer(KIND_BUILD, "建造", 0, seconds, yields, materials, level))
    return out


def _build_index() -> tuple[dict[int, list[Producer]], dict[int, list[Consumer]]]:
    cat = catalog.get_catalog()
    producers: dict[int, list[Producer]] = {}
    consumers: dict[int, list[Consumer]] = defaultdict(list)

    for item_id, entry in cat.products.items():
        raw = entry.get("raw_config") or {}
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            continue
        made = _producers_of(iid, raw, entry, cat)
        if made:
            producers[iid] = made

        materials = _materials(raw)
        if not materials:
            continue
        animal_id = raw.get("animal_id")
        if animal_id:
            # 动物产物的 material 是**饲料**：消费者是动物，不是产物本身
            try:
                aid = int(animal_id)
            except (TypeError, ValueError):
                aid = 0
            for mid, cnt in materials:
                consumers[mid].append(Consumer(aid, name_of(aid), cnt, USE_FEED))
            continue
        category = raw.get("category")
        # 装饰/建筑的原料是「建造」，其余（工厂/厨房）都是「配方」——
        # 混成一种会让「枫木的下游」显示成「配方：白色凉亭」，看着像能下锅。
        kind = USE_BUILD if category == 8 else USE_RECIPE
        for mid, cnt in materials:
            consumers[mid].append(Consumer(iid, name_of(iid), cnt, kind))

    for building_id, entry in cat.buildings.items():
        raw = entry.get("raw_config") or {}
        material = raw.get("material")
        if not isinstance(material, dict):
            continue
        try:
            mid = int(material.get("id"))
            cnt = int(material.get("count") or 1)
            bid = int(building_id)
        except (TypeError, ValueError):
            continue
        consumers[mid].append(Consumer(bid, name_of(bid), max(1, cnt), USE_BUILD))

    for mid in producers:
        producers[mid] = sorted(producers[mid], key=lambda p: (p.seconds or 10 ** 9, p.kind))
    return producers, dict(consumers)


def _index():
    global _INDEX
    if _INDEX is None:
        _INDEX = _build_index()
    return _INDEX


def rebuild() -> None:
    """配置表换了就重建索引（界面/自检用；正常进程内只建一次）。"""
    global _INDEX, _ANIMAL_INDEX
    _INDEX = None
    _ANIMAL_INDEX = None


# --------------------------------------------------------------------------- 查询

def producers(item_id: object) -> list[Producer]:
    """这件东西**怎么来** → 产线列表（空 = 配置表里没有生产配方）。"""
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return []
    return list(_index()[0].get(iid) or [])


def consumers(item_id: object) -> list[Consumer]:
    """这件东西**被谁要** → 下游列表（配方原料 / 饲料 / 建造）。"""
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return []
    return list(_index()[1].get(iid) or [])


def source_of(item_id: object) -> tuple[str, str]:
    """`(来源码, 说明)` —— 多产线时按「最快」那条说，其余括号里补一句。"""
    made = producers(item_id)
    if not made:
        return KIND_SHOP, f"{KIND_LABELS[KIND_SHOP]}（配置表没有生产配方）"
    best = made[0]
    detail = f"{KIND_LABELS.get(best.kind, best.kind)}（{best.name}"
    if best.seconds:
        detail += f" {human_time(best.seconds)}/份"
    detail += "）"
    if len(made) > 1:
        detail += f" 等 {len(made)} 条产线"
    return best.kind, detail


def lead_time(item_id: object, *, stock: dict | None = None,
              depth: int = 3) -> int | None:
    """从零开始做出**一件**要多久（秒，含上游原料；库存足够的原料不计时）。

    `None` = 做不出来（没有产线，或上游有做不出来的原料）。
    """
    value, _path = _lead(item_id, stock or {}, max(0, int(depth)), set())
    return value


def _lead(item_id: object, stock: dict, depth: int,
          seen: set[int]) -> tuple[int | None, list[int]]:
    try:
        iid = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, []
    if iid in seen:
        return None, []
    made = producers(iid)
    if not made:
        return None, []
    best: int | None = None
    best_path: list[int] = []
    for producer in made:
        extra = 0
        path: list[int] = []
        ok = True
        if depth > 0:
            for mid, count in producer.materials:
                if int(stock.get(mid) or 0) >= count:
                    continue
                sub, sub_path = _lead(mid, stock, depth - 1, seen | {iid})
                if sub is None:
                    ok = False
                    break
                if sub > extra:
                    extra, path = sub, sub_path
        if not ok:
            continue
        total = producer.seconds + extra
        if best is None or total < best:
            best, best_path = total, path
    return best, best_path


def chain(item_id: object, *, stock: dict | None = None,
          depth: int = 3) -> list[dict]:
    """来源链：`[{item_id, name, kind, name_of_producer, seconds}, …]`（最终物品在前）。"""
    stock = stock or {}
    out: list[dict] = []
    seen: set[int] = set()

    def walk(iid: int, left: int) -> None:
        if iid in seen or left < 0:
            return
        seen.add(iid)
        made = producers(iid)
        if not made:
            return
        producer = made[0]
        out.append({
            "item_id": iid, "name": name_of(iid), "kind": producer.kind,
            "producer": producer.name, "seconds": producer.seconds,
        })
        # 养殖/种植/果树/钓鱼是**链条终点**：动物不是「做」出来的，再往下追饲料
        # 只会把「牛奶 ← 奶牛」写成「牛奶 ← 奶牛 ← 饲料厂」，反而看不出卡在哪。
        if producer.kind in (KIND_ANIMAL, KIND_CROP, KIND_TREE, KIND_FISH):
            return
        missing = [(mid, count) for mid, count in producer.materials
                   if int(stock.get(mid) or 0) < count]
        if not missing:
            return
        # 只跟**最慢**的那条原料链：那才是真正的瓶颈
        def cost(pair):
            return lead_time(pair[0], stock=stock, depth=max(0, left - 1)) or -1
        mid, _count = max(missing, key=cost)
        walk(mid, left - 1)

    try:
        walk(int(item_id), max(0, int(depth)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return []
    return out


def chain_text(item_id: object, *, stock: dict | None = None, depth: int = 3) -> str:
    """`奶油 ← 牛奶 ← 奶牛` 一行。

    中间节点写**物品名**（牛奶），终点写**产出者**（奶牛）—— 因为用户要的是
    「先收奶、再排乳品厂」，不是「乳品厂 ← 奶牛」这种把建筑和动物混在一起的链。
    """
    nodes = chain(item_id, stock=stock, depth=depth)
    if not nodes:
        return f"{name_of(item_id)}（没有生产配方）"
    parts = [name_of(item_id)]
    for node in nodes[1:]:
        parts.append(node["name"])
        # 终点补一句「谁产的」：牛奶 ← 奶牛、苹果 ← 苹果树。
        # 农田/厨房/钓鱼是泛称，不加（「小麦 ← 农田」等于没说）。
        if node["kind"] in (KIND_ANIMAL, KIND_TREE):
            parts.append(node["producer"])
    return " ← ".join(parts)


def order_demand(store) -> dict[int, int]:
    """当前订单板还要多少（按物品汇总，**只算未完成的单**）。"""
    if store is None:
        return {}
    try:
        import order_lover as ol

        board = [ol.Order.from_row(row) for row in store.order_board()]
    except Exception:  # noqa: BLE001 —— 订单读不到只是少一列，不该让谱系整体失败
        return {}
    out: dict[int, int] = defaultdict(int)
    for order in board:
        if getattr(order, "finished", False):
            continue
        try:
            for item_id, count in order.demand().items():
                out[int(item_id)] += int(count)
        except Exception:  # noqa: BLE001
            continue
    return dict(out)


def uses(item_id: object, *, demand: dict | None = None) -> list[str]:
    """这件东西**有什么用** → 人话列表（订单 / 配方 / 饲料 / 建造 / 出售价）。"""
    iid = int(item_id)  # type: ignore[arg-type]
    demand = demand or {}
    out: list[str] = []
    if demand.get(iid):
        out.append(f"订单还要 {demand[iid]}")
    seen = set()
    for consumer in consumers(iid):
        text = consumer.describe()
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
    price = sell_price(iid)
    if price:
        out.append(f"可出售（单价 {price:g}）")
    return out


def sell_price(item_id: object) -> float:
    """配置表里的 `worth`（0 = 不可卖 / 不值钱）。"""
    try:
        entry = catalog.get_catalog().entry(int(item_id))  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        return 0.0
    raw = (entry or {}).get("raw_config") or {}
    try:
        return float(raw.get("worth") or 0)
    except (TypeError, ValueError):
        return 0.0


def explain(item_id: object, *, stock: dict | None = None,
            demand: dict | None = None, depth: int = 3) -> list[str]:
    """一件物品的完整画像（给界面/日志用）。"""
    iid = int(item_id)  # type: ignore[arg-type]
    stock = stock or {}
    made = producers(iid)
    lines = [f"{name_of(iid)}（{iid}）｜ " +
             (made[0].describe() if made else KIND_LABELS[KIND_SHOP])]
    if made:
        lines.append("  来源：" + chain_text(iid, stock=stock, depth=depth))
        total = lead_time(iid, stock=stock, depth=depth)
        if total is not None and total > (made[0].seconds or 0):
            lines.append(f"  整链约 {human_time(total)}（含上游缺料）")
    have = int(stock.get(iid) or 0)
    need = int((demand or {}).get(iid) or 0)
    if have or need:
        lines.append(f"  库存 {have}" + (f"（订单还要 {need}）" if need else ""))
    used = uses(iid, demand=demand)
    if used:
        lines.append("  用途：" + "；".join(used[:6]))
    return lines


def short_hint(item_id: object, *, stock: dict | None = None,
               demand: dict | None = None, depth: int = 3) -> str:
    """一句话「缺了怎么补」—— 给 `store_policy` 的缺料说明用。"""
    iid = int(item_id)  # type: ignore[arg-type]
    made = producers(iid)
    if not made:
        return f"{name_of(iid)}：{KIND_LABELS[KIND_SHOP]}，没有生产配方"
    producer = made[0]
    text = f"{chain_text(iid, stock=stock, depth=depth)}（{producer.describe()}）"
    total = lead_time(iid, stock=stock, depth=depth)
    if total is not None:
        text += f"，整链约 {human_time(total)}"
    return text


def rows(*, stock: dict | None = None, demand: dict | None = None,
         only_supply: bool = True, limit: int = 0) -> list[dict]:
    """整张谱系表（界面「物品谱系」页直接用）。

    只列**有生产配方或有下游用途**的物品（`only_supply=True`）：499 件里有一半是
    装饰/工具，铺出来只会把真正要看的东西挤下去。库存/订单里出现过的照样保留。
    """
    cat = catalog.get_catalog()
    stock = stock or {}
    demand = demand or {}
    out: list[dict] = []
    for item_id in cat.products:
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            continue
        made = producers(iid)
        cons = consumers(iid)
        have = int(stock.get(iid) or 0)
        need = int(demand.get(iid) or 0)
        if only_supply and not made and not cons and not have and not need:
            continue
        source_kind, source_detail = source_of(iid)
        total = lead_time(iid, stock=stock) if made else None
        materials = "、".join(f"{name_of(mid)}×{cnt}" for mid, cnt in made[0].materials) \
            if made else ""
        used = uses(iid, demand=demand)
        out.append({
            "item_id": iid,
            "name": name_of(iid),
            "source_kind": source_kind,
            "source": source_detail,
            "chain": chain_text(iid, stock=stock) if made else "",
            "seconds": made[0].seconds if made else 0,
            "time": human_time(total) if total is not None else "—",
            "materials": materials,
            "uses": "；".join(used[:4]),
            "stock": have,
            "missing": max(0, need - have),
            "level": made[0].level if made else 0,
            "tone": "warn" if need > have else ("ok" if made else "idle"),
        })
    out.sort(key=lambda r: (-r["missing"], r["source_kind"], r["item_id"]))
    return out[:limit] if limit else out


# --------------------------------------------------------------------------- 自检

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    rebuild()

    # --- 四条产线各认一遍 ---
    milk = producers(202002)
    check("牛奶是养殖产物（奶牛，1 小时/瓶）",
          bool(milk) and milk[0].kind == KIND_ANIMAL and milk[0].name == "奶牛"
          and milk[0].seconds == 3600, str(milk[:1]))
    cream = producers(204010)
    check("奶油是工厂货（乳品厂，配料牛奶×1）",
          bool(cream) and cream[0].kind == KIND_FACTORY and cream[0].name == "乳品厂"
          and (202002, 1) in cream[0].materials, str(cream[:1]))
    wheat = producers(201001)
    check("小麦是种植（农田，2 分钟）",
          bool(wheat) and wheat[0].kind == KIND_CROP and wheat[0].seconds == 120,
          str(wheat[:1]))
    apple = producers(205001)
    check("苹果来自果树（106001，不是农田）",
          bool(apple) and apple[0].kind == KIND_TREE, str(apple[:1]))
    noodle = producers(304001)
    check("拉面来自厨房", bool(noodle) and noodle[0].kind == KIND_KITCHEN,
          str(noodle[:1]))
    fish = producers(301001)
    check("鲢鱼来自钓鱼", bool(fish) and fish[0].kind == KIND_FISH, str(fish[:1]))
    pavilion = producers(401001)
    check("白色凉亭是建造（要建材）",
          bool(pavilion) and pavilion[0].kind == KIND_BUILD and pavilion[0].materials,
          str(pavilion[:1]))
    check("工具类没有产线（不瞎编一个来源）", producers(901001) == [])

    # --- 蜂箱：产物侧没写 `animal_id`，得顺着「物种 → 住哪个栏」补 ---
    honey = producers(211001)
    check("蜂糖归蜂箱（category=1 是谷仓品类，不等于「种植农田」）",
          bool(honey) and honey[0].kind == KIND_HIVE and honey[0].building_id == 107001
          and honey[0].seconds == 57600,
          " ｜ ".join(p.describe() for p in honey) or "没有产线")
    check("鸡蛋不受影响（产物侧写了 animal_id，仍按物种说）",
          bool(producers(202001)) and producers(202001)[0].kind == KIND_ANIMAL,
          str(producers(202001)[:1]))
    check("蜂蜜的整链把蜂箱那 16 小时算进去了",
          (lead_time(204085) or 0) >= 57600, str(lead_time(204085)))

    # --- 用途反向索引 ---
    milk_uses = consumers(202002)
    names = {c.name for c in milk_uses}
    check("牛奶的下游是乳品厂（奶油/黄油/奶酪都要它）",
          {"奶油", "黄油", "奶酪"} <= names, str(sorted(names)))
    wheat_uses = {c.name: c.count for c in consumers(201001)}
    check("小麦同时是面包（×3）和鸡饲料（×2）的原料",
          wheat_uses.get("面包") == 3 and wheat_uses.get("鸡饲料") == 2,
          str(wheat_uses))
    feed_uses = consumers(203001)
    check("鸡饲料的消费者是母鸡（饲料口径，不是配方）",
          bool(feed_uses) and feed_uses[0].kind == USE_FEED
          and feed_uses[0].name == "母鸡", str(feed_uses[:1]))
    build_uses = consumers(305001)
    check("建材的下游是建筑（建造口径，不是配方）",
          any(c.kind == USE_BUILD for c in build_uses), str(build_uses[:2]))

    # --- 链与整链耗时 ---
    text = chain_text(204010, stock={})
    check("奶油整链能追到奶牛（奶油 ← 牛奶 ← 奶牛）",
          text.startswith("奶油") and "牛奶" in text and "奶牛" in text, text)
    cream_lead = lead_time(204010, stock={203002: 1})     # 有牛饲料（否则还要先做饲料）
    milk_lead = lead_time(202002, stock={203002: 1})
    check("整链耗时 = 工厂 20 分 + 牛奶 1 小时（不是只算工厂）",
          cream_lead == 1200 + 3600 and milk_lead == 3600,
          f"{cream_lead} / {milk_lead}")
    check("原料（饲料）也缺时，整链把做饲料的时间算进去",
          (lead_time(202002, stock={}) or 0) > 3600,
          str(lead_time(202002, stock={})))
    check("仓里有牛奶时，奶油的整链只剩工厂那 20 分钟",
          lead_time(204010, stock={202002: 1}) == 1200,
          str(lead_time(204010, stock={202002: 1})))
    check("原料做不出来 → 整链也做不出来（不假装能补）",
          lead_time(401001, stock={}) is None, str(lead_time(401001, stock={})))

    # --- 人话 ---
    hint = short_hint(202002)
    check("缺牛奶的提示说清「谁产、多久」，不是「不能生产」",
          "奶牛" in hint and "小时" in hint, hint)
    lines = explain(204010, stock={}, demand={204010: 2})
    joined = " ".join(lines)
    check("explain 三段齐全（产线/来源/用途）",
          "乳品厂" in joined and "来源" in joined and "订单还要 2" in joined, joined)

    # --- 表格 ---
    table = rows(stock={202002: 3}, demand={202002: 5})
    first = table[0] if table else {}
    check("谱系表把缺货的排在最前（牛奶 5 要/3 有 → 缺 2）",
          first.get("item_id") == 202002 and first.get("missing") == 2, str(first)[:160])
    check("谱系表带来源与用途两列",
          all(key in (table[0] if table else {}) for key in ("source", "uses", "time")),
          str(sorted((table[0] if table else {}))))
    check("只有产线/用途的物品才进表（白兰花这类装饰不刷屏）",
          801001 not in {row["item_id"] for row in table}
          and any(row["item_id"] == 204010 for row in table))

    # --- 时间格式 ---
    check("时间格式：秒/分/小时/天都不串",
          human_time(30) == "30 秒" and human_time(120) == "2 分钟"
          and human_time(3600) == "1 小时" and human_time(90000) == "1 天 1 小时",
          f"{human_time(30)} / {human_time(120)} / {human_time(3600)} / {human_time(90000)}")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"item_graph 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    item = sys.argv[1] if len(sys.argv) > 1 else "204010"
    for line in explain(item):
        print(line)
