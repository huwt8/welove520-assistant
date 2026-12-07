"""农场：农田、果园花圃、工厂、养殖、仓库 的页面构建（2026-10-26 P3 从 `welove520.py` 搬出）。

页面 = 纯数据（`dict` 列表），**一个 Qt 控件都不碰**；渲染层在 `welove520.py`。
判据不在这一层：这里只把上游模块算好的东西摆成卡片与表格。
"""

from __future__ import annotations

import copy
from datetime import datetime
import json
import math
import re
import time
from pathlib import Path

import factory_lover as factory_mod
import farm_fishery as ffi  # 鱼饵垂钓：诱饵/海鲜这 6 件只在那一页监控
import farm_terrain as fter
import item_graph as graph_mod
import feed_lover_animals as animals_mod
import lover_tick as tick_mod

from ui.panels import (
    _animal_source,
    _ctx_store,
    _feed_factory_blocks,
    _same_snapshot,
    crop_state,
    field_stats,
    now_ms,
    report_time_ms,
    terrain_summary,
)

from ui.blocks import (
    MAX_CARD_LINES,
    card,
    cards,
    fmt_dur,
    fmt_ts,
    item_name,
    messages_of,
    note,
    num,
    page,
    records,
    s,
    titled,
)


def page_fields(doc: object, cat, meta: dict) -> dict:
    fields = records(next((m.get("fields") for m in messages_of(doc) if "fields" in m), []))
    base_ms = report_time_ms(meta)
    entries = []
    for item in fields:
        crop = item.get("plant_item_id")
        state = crop_state(item, base_ms)
        left = num(item.get("left_time"))
        crop_ms = num(item.get("plant_time"))
        # 生长期 = 配置生长时长（最可靠）。退路：成熟时刻 - 种植时刻，
        # 但那条要用**真实成熟时刻**，不能用快照时刻（快照旧了会算成 21 分 50 秒这种怪值）。
        span_ms = tick_mod.crop_produce_ms(crop) if state["planted"] else None
        if span_ms is None and left is not None and crop_ms and crop_ms > 0:
            try:
                span_ms = int(tick_mod.field_mature_ms(item, base_ms) or 0) - int(crop_ms) or None
            except Exception:  # noqa: BLE001
                span_ms = None
        lines = []
        if state["planted"]:
            # 卡片上**固定两行**：种植时间 / 预计成熟时刻 —— 一眼就能看到「几点种的、几点熟、
            # 还剩多久」。原生键（plant_time / left_time）放进 tooltip，卡片别塞成文档。
            grown = num(item.get("plant_time"))
            grown_text = fmt_dur(now_ms() - int(grown)) if grown and grown > 0 else "—"
            lines.append(f"种植 {fmt_ts(item.get('plant_time'))} ｜ 已生长 {grown_text}")
            if left is None:
                lines.append("成熟 — 本段没有 left_time（已种植时应有）")
            elif state["ripe"]:
                over = int(now_ms()) - int(state.get("due_ms") or 0)
                lines.append(f"成熟 {state['mature_text']} ｜ 已超时 {fmt_dur(max(0, over))}")
            else:
                remain = int(state.get("due_ms") or 0) - int(now_ms())
                lines.append(f"成熟 {state['mature_text']} ｜ 还剩 {fmt_dur(max(0, remain))}")
            if span_ms:
                lines.append(f"生长期 {fmt_dur(span_ms)}")
        else:
            # 空地**不出卡片**（2026-10-30 用户：「农田不显示这种卡片」）——
            # 空地没有任何可看的状态，铺满了还挡住种了东西的地。
            continue
        entries.append(card(
            titled(cat, crop),
            f"({s(item.get('x'))}, {s(item.get('y'))})",
            (state["label"], state["tone"]),
            lines,
            tip=f"地块实例 id={s(item.get('id'))} ｜ 朝向 rotate={s(item.get('rotate'))} "
                f"｜ 来源 plant_source={s(item.get('plant_source'))} "
                f"｜ 种植 plant_time={s(item.get('plant_time'))} "
                f"｜ 剩余 left_time={state['left_raw']} "
                f"｜ 成熟判定 {state['verdict']}",
        ))
    empty = sum(1 for item in fields if not (num(item.get("plant_item_id")) or 0) > 0)
    stats = field_stats(fields, base_ms)
    ripe, growing = stats["ripe"], stats["growing"]
    # 2026-10-20：果树 / 花丛整段搬去「果园花圃」页（`page_orchard`）——
    # 它们的字段与地块完全两套，挤一页要来回滚，而且角标被「果树 N / 花丛 M」拖长。
    badge = f"{len(fields)} 块 · 成熟 {ripe} · 生长 {growing} · 空 {empty}"
    # 2026-11-12 用户要求「更简洁」：块尾「★ 已成熟 / 生长中 / 空地」那行解释删掉
    # —— 数字已在页角标里，卡片本身也带状态。
    blocks = [cards("地块", entries)]
    return page("fields", "农田", "农场", badge, blocks)


def page_orchard(doc: object, cat, meta: dict) -> dict:
    """果园花圃 —— **果树 / 花丛 / 蜂箱**的状态，以及收获 / 复活 / 请好友复活 / 砍伐。

    2026-10-20 用户要求：「农田中果树和花丛的状态信息和收获、复活、砍伐相关操作独立一页」。
    以前它们挂在农田页末尾，三个问题：

    * 地块（`fields`）与地形（`fruit_trees` / `flower_bushes`）字段完全两套，
      挤在一页要来回滚才看得全；
    * 农田页角标被「果树 N / 花丛 M」拖长，日常只关心地块时反而看不清；
    * 状态口径与按钮分居两处（页面自己算一份、操作行另算一份），
      会出现「页面说可收、按钮说不能收」。

    2026-10-30 用户再次改口径：「删除果树一棵树一张卡片部分，把所有果树花丛做成逐棵操作
    那种每行显示状态（成熟 / 枯萎 / 待复活）、剩余生长时间、收获次数，操作也集成在同一块」。
    所以这一页现在只剩**一行数字汇总**：一棵/一丛/一只一行由操作层
    （`lover_actions._orchard_ops`）出，状态与按钮同一行、同一份 `farm_terrain.view()` 判据。
    """
    base_ms = report_time_ms(meta)
    store = _ctx_store(meta)
    stock = fter.stock_of(store) if store is not None else {}
    trees = bushes = hives = None
    if store is not None and _same_snapshot(store, doc, meta):
        # 写操作回写的是**库**（`farm_terrain` 表 + 原始 JSON），手里这份 doc 还是
        # 加载那一刻的 —— 与养殖页同一套取舍：是当前快照就优先读库。
        trees = fter.rows_of(store, fter.KIND_TREE)
        bushes = fter.rows_of(store, fter.KIND_BUSH)
        hives = fter.rows_of(store, fter.KIND_HIVE)
    else:
        def segment(key: str) -> list[dict]:
            return records(next((m.get(key) for m in messages_of(doc) if key in m), []))

        trees, bushes, hives = (segment("fruit_trees"), segment("flower_bushes"),
                                segment("beehives"))

    stats = terrain_summary(trees=trees, bushes=bushes, hives=hives, stock=stock)
    trees_n, bushes_n, hives_n = stats["tree"], stats["bush"], stats["hive"]
    badge = f"果树 {trees_n}（可收 {stats['tree_ready']} · 待复活 {stats['tree_revive']}）"
    if bushes_n:
        badge += f" · 花丛 {bushes_n}（枯竭 {stats['bush_dead']}）"
    else:
        badge += " · 花丛 0"
    if hives_n:
        badge += f" · 蜂箱 {hives_n}（可收 {stats['hive_ready']}）"

    # 2026-11-12 用户要求「更简洁」：块首「汇总：…」解释行删掉 —— 数字都在角标里，
    # 每棵/每丛/每箱一行的状态在下方操作区。
    blocks: list[dict] = []
    if not (trees_n or bushes_n or hives_n):
        blocks.append(note("本号快照里没有果树 / 花丛 / 蜂箱（Lv15 / Lv39 解锁），"
                           "种下之后这里会出现逐棵行。"))
    return page("orchard", "果园花圃", "农场", badge, blocks)


def page_factories(doc: object, cat, meta: dict) -> dict:
    """工厂页 —— **不含饲料厂**（105001）。饲料厂在「养殖」页。

    2026-10-19 用户要求「饲料厂转移到养殖栏」：饲料是养殖的上游，一锅 3 份、
    一份喂一只，队列/可收/空位与「这一轮能喂几只」直接相关；留在工厂页会让人
    为了看饲料库存来回切两页。这里只过滤，明细逻辑一字不动。

    2026-10-31 用户要求：「工厂（一座一张卡片）、工厂产品明细、工厂全字段都删除，
    优化逐厂操作 · 一座厂一张卡片显示」—— 所以这一页只剩**一行数字汇总**，
    每座厂的队列槽位明细与操作全在下面的「逐厂操作」卡片里
    （`lover_actions._factory_cards`：工厂信息一行 + 每个队列槽位一小行）。
    """
    factories = records(next((m.get("factories") for m in messages_of(doc) if "factories" in m), []))
    feed_count = sum(1 for f in factories if animals_mod.is_feed_factory(f.get("item_id")))
    factories = [f for f in factories if not animals_mod.is_feed_factory(f.get("item_id"))]
    ready_count = 0
    total_used = total_slots = 0
    for factory in factories:
        products = records(factory.get("products"))
        # 「待收」只认 factory_lover.is_ready_product（left_time 缺失 != 完工）——
        # 以前 `(num(left_time) or 0) <= 0` 会把「字段还没下发」画成 ✔ 可收，
        # 于是糕点铺一直挂着一条收不掉的「玉米松饼待收」。
        ready_count += len([p for p in products if factory_mod.is_ready_product(p)])
        total_used += len(products)
        total_slots += int(num(factory.get("capacity")) or 0)
    # 2026-11-12 用户要求「更简洁」：块首「汇总：…」解释行删掉 —— 数字都在角标里，
    # 每座厂的队列槽位与操作在「逐厂操作」卡片里。
    return page("factories", "工厂", "农场",
                f"{len(factories)} 座 · 队列 {total_used}/{total_slots} · 待收 {ready_count}"
                + (f" ｜ 饲料厂 {feed_count} 座 → 养殖页" if feed_count else ""), [])


def page_yards(doc: object, cat, meta: dict) -> dict:
    """养殖页 —— **只剩饲料厂区块**（2026-10-31 用户口径）。

    用户要求删掉「兽栏（一栏一张卡片）」「动物明细（yards[].animals 拍平）」
    「饲料厂队列明细（factories[].products 拍平）」「饲料库存（货仓 category 2）」
    四块：逐栏操作在页面下方的操作区（一栏一行，带喂食/收取按钮），
    饲料厂的收/排也在养殖页的操作区 —— 这一页不再重复画一份只读明细。
    """
    yards, animals, origin = _animal_source(doc, meta)
    feed_factory_n = sum(
        1 for f in records(next((m.get("factories") for m in messages_of(doc)
                                 if "factories" in m), []))
        if animals_mod.is_feed_factory(f.get("item_id")))
    return page("yards", "养殖", "农场",
                f"{len(yards)} 栏 · {len(animals)} 只"
                + (f" · 饲料厂 {feed_factory_n} 座" if feed_factory_n else ""),
                _feed_factory_blocks(doc, cat, meta))


#: 服务端的仓库分类号：`1` = 谷仓（农产品），`2` = 货仓（物品）。其余分类号目前都是空仓。
BARN_CATEGORY = 1
GOODS_CATEGORY = 2


def _producer_of(item_id: int) -> dict:
    """这件东西**是谁产的** → `{kind, owner, owner_id, seconds}`。

    `kind` 用 `item_graph` 的产线种类（`crop` / `tree` / `animal` / `factory` / …）。
    同一件东西可能有多条产线（既能种、又能做），这里按**「仓库里这份最可能来自哪」**
    排优先级，顺序与 `store_policy.item_source` 的分派保持一致：

    1. `crop` / `tree` —— 谷仓的农产品，先认种 / 摘；
    2. `factory` —— 货仓的加工品，认那座厂（自动补货就是按厂排产）；
    3. `animal` —— 养殖产物（鸡蛋 / 牛奶 / 羊毛），等动物栏收；
    4. 其余（`kitchen` / `fish` / 没有产线）—— 工具、建材、票券这类，买来的或活动给的。
    """
    made = graph_mod.producers(item_id)
    if not made:
        return {"kind": "", "owner": "", "owner_id": 0, "seconds": 0}
    for kind in ("crop", "tree", "factory", "animal"):
        for one in made:
            if one.kind == kind:
                return {"kind": kind, "owner": one.name,
                        "owner_id": int(one.building_id or 0),
                        "seconds": int(one.seconds or 0)}
    best = made[0]
    return {"kind": best.kind, "owner": best.name,
            "owner_id": int(best.building_id or 0), "seconds": int(best.seconds or 0)}


def _warehouse_bundle(doc: object, cat) -> dict:
    """把 `warehouses` 解析**一次**，两个仓库页各取自己那一半（拆分不重复算）。

    返回：

    * `items`：每件东西一条 —— `category / item_id / name / count / kind / owner / owner_id`；
    * `caps`：`{1: 谷仓容量, 2: 货仓容量}`（来自基础段 `crops_capacity` / `goods_capacity`）；
    * `totals`：`{分类号: 总数量}`；`houses`：每个仓库分类一条（概览卡用）。
    """
    warehouses = records(next((m.get("warehouses") for m in messages_of(doc) if "warehouses" in m), []))
    base = next((m for m in messages_of(doc) if num(m.get("crops_capacity")) is not None
                 or num(m.get("goods_capacity")) is not None), {})
    # 容量是整数（`num()` 会把 600 读成 600.0，卡片上就会写「600.0」）
    caps = {BARN_CATEGORY: int(num(base.get("crops_capacity")) or 0) or None,
            GOODS_CATEGORY: int(num(base.get("goods_capacity")) or 0) or None}
    totals: dict[int, int] = {}
    houses: list[dict] = []
    items: list[dict] = []
    for house in warehouses:
        category = int(num(house.get("category")) or 0)
        rows = records(house.get("items"))
        subtotal = 0
        for item in rows:
            item_id = int(num(item.get("item_id")) or 0)
            count = int(num(item.get("count")) or 0)
            made = _producer_of(item_id)
            items.append({"category": category, "item_id": item_id,
                          "name": item_name(cat, item_id) or f"未知道具 {item_id}",
                          "count": count,
                          "kind": made["kind"], "owner": made["owner"],
                          "owner_id": made["owner_id"]})
            subtotal += count
        totals[category] = totals.get(category, 0) + subtotal
        houses.append({"category": category, "kinds": len(rows), "total": subtotal})
    return {"items": items, "caps": caps, "totals": totals, "houses": houses}


def _cap_card(label: str, category: int, uses: int, cap, lines: list[str], tip: str) -> dict:
    """容量卡（谷仓 / 货仓各一张）：占用多少、还剩多少、谁占得最多。"""
    pct = f"{uses * 100 // cap}%" if cap else "—"
    return card(f"{label} · category {category}",
                f"占用 {uses}/{s(cap)}（{pct}）" if cap else f"占用 {uses}（容量未知）",
                ("容量监控中", "ok") if cap else ("缺容量数据", "idle"),
                lines or ["（空）"], tip=tip)


def page_barn(doc: object, cat, meta: dict) -> dict:
    """**谷仓**（category 1）—— 只剩容量卡（2026-10-31 用户口径）。

    用户要求删掉「按来源分类（作物 / 果树花丛）」「谷仓明细（按来源 → 道具ID 排序）」
    「全部仓库分类（14 个分类号）」「自动化通道状态（每条通道一条独立线程）」四块：
    谷仓页只回答「装了多少、还剩多少、谁占得最多」，补货/种什么在操作区与其它页。
    """
    bundle = _warehouse_bundle(doc, cat)
    everything = [one for one in bundle["items"] if one["category"] == BARN_CATEGORY]
    # 鱼饵 / 海鲜由「鱼饵垂钓」页专管（2026-10-29 用户要求）：
    # **从这一页的清单里去掉**，但容量数字仍然按真实占用算（服务端就是这么算的）。
    moved = [one for one in everything if one["item_id"] in ffi.ALL_ITEMS]
    items = [one for one in everything if one["item_id"] not in ffi.ALL_ITEMS]
    cap = bundle["caps"].get(BARN_CATEGORY)
    total = sum(one["count"] for one in everything)

    blocks: list[dict] = []
    top_items = sorted(items, key=lambda one: -one["count"])[:MAX_CARD_LINES]
    blocks.append(cards(
        "谷仓容量（category 1）", [_cap_card(
            "谷仓（农产品）", BARN_CATEGORY, total, cap,
            [f"{one['name']} ×{one['count']}" for one in top_items],
            tip="容量来自基础段 `crops_capacity`；category=1 就是服务端的谷仓。"
                "**只放种出来 / 摘下来的东西** —— 加工品在「货仓」页。")]))
    if moved:
        blocks.append(note(
            "有 " + str(len(moved)) + " 件不在这一页了："
            + "、".join(f"{one['name']} ×{one['count']}" for one in moved)
            + "（鱼饵垂钓页专管）。"))
    return page("barn", "谷仓", "农场",
                f"{len(everything)} 种 · {total} 个" + (f" / {s(cap)}" if cap else "")
                + (f" · 另 {len(moved)} 件在鱼饵垂钓页" if moved else ""), blocks)


def page_goods(doc: object, cat, meta: dict) -> dict:
    """**货仓**（category 2）—— 只剩容量卡（2026-10-31 用户口径）。

    用户要求删掉「按工厂分类（一厂一行）」「按工厂分类 · 逐件明细（一厂一张卡）」
    「货仓明细（按工厂 → 道具ID 排序）」「其它仓（不归谷仓 / 货仓的 7 个分类）」四块：
    货仓页只回答「装了多少、还剩多少、主要是什么」，按厂补货在工厂页的逐厂卡片里。
    分组仍算一遍 —— 角标要写「N 座厂」。
    """
    bundle = _warehouse_bundle(doc, cat)
    everything = [one for one in bundle["items"] if one["category"] == GOODS_CATEGORY]
    # 鱼饵 / 海鲜搬到「鱼饵垂钓」页（2026-10-29 用户要求）：清单里不列，
    # 容量仍按真实占用算 —— 否则「占用 548/600」会和游戏里对不上。
    moved = [one for one in everything if one["item_id"] in ffi.ALL_ITEMS]
    items = [one for one in everything if one["item_id"] not in ffi.ALL_ITEMS]
    cap = bundle["caps"].get(GOODS_CATEGORY)
    total = sum(one["count"] for one in everything)
    factory_count = len({one["owner_id"] for one in items if one["kind"] == "factory"})

    blocks: list[dict] = []
    top_items = sorted(items, key=lambda one: -one["count"])[:MAX_CARD_LINES]
    blocks.append(cards(
        "货仓容量（category 2）", [_cap_card(
            "货仓（物品）", GOODS_CATEGORY, total, cap,
            [f"{one['name']} ×{one['count']}" for one in top_items],
            tip="容量来自基础段 `goods_capacity`；category=2 就是服务端的货仓。"
                "工厂产物与养殖产物都在这，按厂补货在工厂页的逐厂卡片里。")]))
    if moved:
        blocks.append(note(
            "有 " + str(len(moved)) + " 件不在这一页了："
            + "、".join(f"{one['name']} ×{one['count']}" for one in moved)
            + "（鱼饵垂钓页专管）。"))
    return page("goods", "货仓", "农场",
                f"{factory_count} 座厂 · {len(everything)} 种 · {total} 个"
                + (f" / {s(cap)}" if cap else "")
                + (f" · 另 {len(moved)} 件在鱼饵垂钓页" if moved else ""), blocks)


# ============================================================================
# 鱼饵垂钓（2026-10-29）：鱼饵工厂 105027 + 熊猫垂钓大师 105026
# ============================================================================


def _fishery_houses(doc: object, store, base_ms: int):
    """取「渔场」与「鱼饵厂」两座建筑 → `(fishery, bait)`（可能是 None）。

    有库且是当前快照就优先读库（写操作回写后消息就在库里）；否则按报文原文现搭
    `fl.Factory` —— 页面永远画得出来，不因为「没库」就白屏。
    """
    if store is not None:
        return (ffi.fishery(store, now_ms=base_ms),
                ffi.bait_factory(store, now_ms=base_ms))
    houses: dict[int, object] = {}
    for message in messages_of(doc):
        for row in records(message.get("factories")):
            item_id = num(row.get("item_id"))
            if item_id not in (ffi.BUILDING_FISHERY, ffi.BUILDING_BAIT):
                continue
            houses[int(item_id)] = factory_mod.Factory(
                row=dict(row), products=records(row.get("products")), now_ms=base_ms)
    return houses.get(ffi.BUILDING_FISHERY), houses.get(ffi.BUILDING_BAIT)


def page_fishery(doc: object, cat, meta: dict) -> dict:
    """**鱼饵垂钓**：三种诱饵的排产 + 三种海鲜的垂钓/收获 + 周期倒计时。

    2026-10-29 用户要求：「在农场板块新建鱼饵垂钓模块，把鱼饵工厂和熊猫垂钓大师的功能
    集成」，「对应物品监控也只显示在这个页面，从谷仓页面移除」。

    这条产线**不是普通工厂**：`熊猫垂钓大师` 的生产动作是 `fishery/fish`
    （body `fishery_id + seafood_id + rainbow_coin=undefined`），产物 10 秒后才完工，
    再用普通 `factory/harvest` 收。周期状态在全景 `msg_type=104`：

    * `left_time = -1` → 现在可以钓；`>0` → 还要等这么久（= 下次周期）；
    * `fish_count` → 本周期已钓几次（上限 2）；
    * 下一周期时刻 = `op_time + left_time`（本地可算，无需轮询）。

    这一页只画、只解释：判据全在 `farm_fishery`，一个请求都不拼。
    """
    base_ms = report_time_ms(meta)
    store = _ctx_store(meta)
    same = store is not None and _same_snapshot(store, doc, meta)
    st = ffi.state_of(store if store is not None else None,
                      None if same else doc)
    fish_house, bait_house = _fishery_houses(doc if not same else None, store if same else None,
                                             base_ms)
    stock_now = ffi.stock_of(store) if store is not None else {}

    # 2026-11-12 用户要求「更简洁」：页首「这条产线怎么转」长解释删掉
    # （链路口径在 `farm_fishery` 模块注释与各控件 tooltip 里，不占页面）。
    blocks: list[dict] = []

    # ---- 周期 ----
    st_tone = "ok" if st["can_fish"] else ("idle" if st["known"] else "warn")
    cycle_lines = [f"本周期已钓 {st['fish_count']}/{ffi.FISH_PER_CYCLE} 次"]
    if st.get("next_cycle_ms"):
        cycle_lines.append(f"下一周期 {ffi.fmt_clock(st['next_cycle_ms'])}"
                           f"（还要 {ffi.fmt_duration(st['left_ms'])}）")
    cycle_lines.append(f"上次垂钓 {ffi.fmt_clock(st.get('last_fish_time'))}")
    blocks.append(cards("垂钓周期", [card(
        "垂钓状态（left_time / fish_count）",
        st["state_text"] if st["known"] else "读不到周期",
        ("可垂钓" if st["can_fish"] else "冷却中", st_tone),
        cycle_lines)]))

    # ---- 两座建筑 ----
    house_cards: list[dict] = []
    for house, title, tip in (
            (fish_house, "熊猫垂钓大师（渔场）",
             "只干两件事：`fishery/fish` 垂钓、`factory/harvest` 收产物。"
             f"槽位只有 {ffi.capacity_of({'item_id': ffi.BUILDING_FISHERY})} 个，"
             "所以「钓完必须收」才排得进下一次。"),
            (bait_house, "鱼饵工厂",
             "三种诱饵在这里排产（`factory/produce`，一锅 1 份）。"
             "诱饵低于下限时自动一轮会顺手排，受槽位与原料限制。")):
        if house is None:
            house_cards.append(card(f"{title} #{ffi.BUILDING_FISHERY if '渔场' in title else ffi.BUILDING_BAIT}",
                                    "快照里没有", ("缺建筑", "idle"),
                                    [f"配置表 id {ffi.BUILDING_FISHERY if '渔场' in title else ffi.BUILDING_BAIT}"],
                                    tip=tip))
            continue
        growing = list(getattr(house, "growing", []) or [])
        ready = list(getattr(house, "ready", []) or [])
        lines = [f"队列 {len(house.products)}/{house.capacity or '—'}"]
        for one in ready[:4]:
            lines.append(f"可收：{item_name(cat, one.get('item_id'))}"
                         f"（product {one.get('product_id')}）")
        for one in growing[:4]:
            left = factory_mod.product_left_ms(one, now_ms=base_ms)
            lines.append(f"{item_name(cat, one.get('item_id'))} 还剩 {fmt_dur(left)}")
        if not house.products:
            lines.append("（空闲）")
        house_cards.append(card(f"{title} #{house.id}",
                                f"{len(house.products)}/{house.capacity or '—'}"
                                + (f" · 可收 {len(ready)}" if ready else ""),
                                ("生产/垂钓中" if growing else ("可收" if ready else "空闲"),
                                 "ok" if ready else "idle"), lines, tip=tip))
    blocks.append(cards("两座建筑", house_cards))

    # 2026-10-31 用户口径：删「库存（这 6 件只在这一页监控）」与「在生产队列（渔场 / 鱼饵厂）」
    # 两块 —— 库存上下限与在产明细看下方「逐项监控」和操作区，这一页只留周期与两座建筑。
    # `stock_now` 仍算（角标写三种海鲜的现有量）。

    badge = (f"垂钓：{'可钓' if st['can_fish'] else '冷却中'}"
             f"（{st['fish_count']}/{ffi.FISH_PER_CYCLE}）"
             if st["known"] else "垂钓：读不到周期")
    if stock_now:
        badge += " · " + " · ".join(
            f"{item_name(cat, one)} {stock_now.get(one, 0)}" for one in ffi.SEAFOODS)
    return page("fishery", "鱼饵垂钓", "农场", badge, blocks)
