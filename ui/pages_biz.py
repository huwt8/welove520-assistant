"""经营：订单、火车、鸟巢、市场、小动物、熊猫侦探社、厨房 的页面构建（2026-10-26 P3 从 `welove520.py` 搬出）。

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

import checkin_lover as checkin_mod
import farm_market as fmkt
import farm_npc_order as fnpc
import farm_panda as fpd
import farm_secretshop as fss
import farm_train as ftr
import order_lover as ol

from ui.panels import (
    _checkin_state,
    _ctx_store,
    _market_blocks,
    _npc_blocks,
    _panda_blocks,
)

from ui.blocks import (
    card,
    cards,
    fld,
    fmt_ts,
    item_name,
    messages_of,
    note,
    num,
    page,
    records,
    s,
    table,
    titled,
)


def page_orders(doc: object, cat, meta: dict) -> dict:
    """订单页 —— **只剩一行数字 + 逐单操作**（2026-10-31 用户口径）。

    删掉的五块只读视图（订单板卡片 / 订单池卡片 / 订单板全字段 / 订单需求明细 /
    订单池表）与「仓库现有库存」提示，内容全在「逐单操作」那一行里：
    每单写着状态、缺什么、需求（**物品名称**）、收益、自动删判定，按钮也在同一行。

    2026-10-31 追加：**当日完成单数 + 每日奖励两档状态**（10 / 20 单各一个宝箱）。
    数据来自 `msg 226`（order/query 顺带落的 `orders.daily`），领取在下方操作行。
    """
    board = records(next((m.get("orders") for m in messages_of(doc) if m.get("msg_type") == 15), []))
    pool = records(next((m.get("orders") for m in messages_of(doc) if m.get("msg_type") == 16), []))
    need_kinds = len({int(num(item.get("item_id")) or 0)
                      for order in board for item in records(order.get("items"))})
    # 每日奖励：读 meta 的 `orders.daily`（没取过订单板 → 空壳，不猜 0 单）
    store = _ctx_store(meta)
    daily = ol.daily_of(store) if store is not None else {}
    order_count = daily.get("order_count")
    boxes = daily.get("boxes") or []
    ready = ol.ready_boxes(boxes, order_count)
    badge = f"订单板 {len(board)} · 池 {len(pool)}"
    if order_count is not None:
        badge += f" · 今日 {int(order_count)} 单"
    if ready:
        badge += f" · {len(ready)} 档可领"
    text = (f"订单板 {len(board)} 单 ｜ 订单池 {len(pool)} 单待进板 ｜ 共要 {need_kinds} 种物品"
            " —— 每单的状态、缺什么、需求与操作都在下方「逐单操作」里。")
    if order_count is not None or boxes:
        text += " ｜ " + ol.boxes_text(boxes, order_count)
    else:
        text += (" ｜ 每日奖励：还没取过订单板（点「取最新订单」读一次，"
                 "msg 226 会带当日完成单数）")
    return page("orders", "订单", "经营", badge, [note(text)])


def page_train(doc: object, cat, meta: dict) -> dict:
    """火车页 —— **只剩一行数字 + 逐车厢操作**（2026-10-31 用户口径）。

    删掉：农场火车卡片、火车车厢表、火车缺货排产表、列车状态表、车厢明细表。
    状态、车厢需要的产品、装货 / 领奖按钮全在下方「逐车厢操作」里（一处就够）。
    """
    state = _checkin_state(meta)
    segment = state.get("farm_train") or {}
    # ① 显式注入 `_checkin`（自检 / 离线预演）时尊重注入；② 否则优先用当前快照重建，
    #    落盘段只补「上一轮做过什么」。与旧实现同一条纪律，只是不再画那些表。
    injected = isinstance(meta, dict) and isinstance(meta.get("_checkin"), dict)
    live = {} if injected else ftr.segment_from_document(doc)
    trains = (live or segment).get("trains") or []
    boxes = [box for train in trains for box in train.get("boxes") or []]
    ready = sum(1 for box in boxes if (num(box.get("box_status")) or 0) == 2)
    loaded = sum(1 for box in boxes if (num(box.get("box_status")) or 0) == 1)
    empty = sum(1 for box in boxes if (num(box.get("box_status")) or 0) == 0)
    badge = (f"{len(trains)} 列 · {ready} 节可领 · {empty} 节待装" if trains
             else "还没查过火车")
    # 一行数字就够：缺什么写在上面「一键」那行的 hint 里（同一份 `demand`，不重复列一遍）。
    text = (f"{len(trains)} 列车 ｜ {len(boxes)} 节车厢（待装 {empty} · 已装 {loaded} ·"
            f" 可领 {ready}）")
    if not trains:
        text = "还没查过火车：点「跑一轮火车」拉一次全景（`msg_type=127.train_list`）。"
    return page("train", "火车", "经营", badge, [note(text + "。")])


def page_nest(doc: object, cat, meta: dict) -> dict:
    """「经营 · 鸟巢」—— **一张摊开的清单**（2026-10-31 用户口径）。

    删掉：农场鸟巢卡片组、原来的 7 列鸟巢明细表、鸟巢收获记录。
    现在只留一列物品名 + 一列「现成/满额」，**固定顺序**（就是服务端 `nestList` 的顺序，
    不按「可收的排最前」重排）、**整页摊开**（`tall`：不用表内滚轮，跟着页面一起滚）。
    """
    state = _checkin_state(meta)
    segment = state.get("farm_nest") or {}
    nests = segment.get("nests") or []
    ready = [one for one in nests if one.get("ready")]
    badge = (f"{len(ready)} 巢可收" if ready else
             (f"{len(nests)} 巢" if nests else "还没查过"))
    if not nests:
        return page("nest", "鸟巢", "经营", badge,
                    [note("农场鸟巢：还没查过（点下方「查鸟巢」读一次 nestlist）。")])
    rows = [[f"{item_name(cat, one.get('item_id'))}（{s(one.get('item_id'))}）",
             f"{s(one.get('count'))}/{s(one.get('limit'))}"]
            for one in nests]
    return page("nest", "鸟巢", "经营", badge, [
        table(f"鸟巢（共 {len(nests)} 巢 · 现成/满额）",
              [fld("物品", "item_id"), "现成/满额（count/limit）"], rows,
              tall=True, filterable=False),
    ])


def page_market(doc: object, cat, meta: dict) -> dict:
    """「经营 · 市场」—— 货架、刷新点、名单与自动购买（数据在 `farm_market` 段）。"""
    state = _checkin_state(meta)
    segment = state.get("farm_market") or {}
    items = segment.get("items") or []
    live = [one for one in items if not one.get("sold_out")]
    if segment:
        badge = f"{len(live)}/{len(items)} 格在售"
    else:
        badge = "还没查过"
    return page("market", "市场", "经营", badge, [
        *_market_blocks(state),
    ] + ([note(f"最近一次刷新：{segment.get('checked_at') or '—'}。")] if segment else []))


def page_npc(doc: object, cat, meta: dict) -> dict:
    """「经营 · 小动物」—— 找物品订单池、按名单完成 / 取消（数据在 `farm_npc` 段）。"""
    state = _checkin_state(meta)
    segment = state.get("farm_npc") or {}
    orders = segment.get("orders") or []
    arrived = [one for one in orders if one.get("arrived")]
    if segment:
        badge = f"{len(orders)} 单 · {len(arrived)} 单已到场"
    else:
        badge = "还没查过"
    return page("npc", "小动物", "经营", badge, [
        *_npc_blocks(state),
    ] + ([note(f"最近一次刷新：{segment.get('checked_at') or '—'}。")] if segment else []))


def page_panda(doc: object, cat, meta: dict) -> dict:
    """「经营 · 熊猫侦探社」—— 雇佣状态、找物品、买数量最多那档（数据在 `farm_panda` 段）。"""
    state = _checkin_state(meta)
    segment = state.get("farm_panda") or {}
    info = segment.get("info") or {}
    watch = fpd.load_watch()
    offers = segment.get("offers") or []
    target = fpd.target_item(watch)
    if not segment:
        badge = "还没查过"
    elif not info.get("hired"):
        badge = "未雇佣"
    elif info.get("sleeping"):
        badge = f"睡觉中 · {fpd.fmt_duration(info.get('sleep_left_ms'))}后醒"
    elif info.get("has_result"):
        badge = f"{len(offers)} 档待买"
    else:
        badge = ("可以寻找 · " + fpd.item_label(target)) if target else "可以寻找（名单空）"
    return page("panda", "熊猫侦探社", "经营", badge, [
        *_panda_blocks(state),
    ] + ([note(f"最近一次刷新：{segment.get('checked_at') or '—'}。")] if segment else []))


def page_secret_shop(doc: object, cat, meta: dict) -> dict:
    """「经营 · 神秘商店」—— 每天 20:00 刷新，用彩券 / 水晶换物品（数据在 `farm_secretshop` 段）。

    页面只画两排**数量**（用户 2026-10-31 口径：「添加以下物品的库存数量显示，
    只显示数量就可以，精简显示」）：10 种货币 + 31 件可能刷出来的东西。
    逐件兑换的按钮在下方「逐件兑换」操作区（`attach_actions` 的 `secretshop` 分支）。
    """
    state = _checkin_state(meta)
    segment = state.get("farm_secretshop") or {}
    offers = segment.get("offers") or []
    store = _ctx_store(meta)
    stock = fss.stock_of(store) if store is not None else {}
    live = [one for one in offers if int(one.get("buy_left") or 0) != 0]
    badge = f"{len(live)}/{len(offers)} 件可换" if segment else "还没查过"
    blocks: list[dict] = [
        cards("神秘商店 · 货币（彩券 / 水晶）", fss.currency_rows(stock),
              note="彩券 910001~910005 / 水晶 911001~911005（兑换用的两种货币，只显示数量）"),
        cards(f"可能刷出的物品 · 库存（{len(fss.POOL_IDS)} 件）",
              fss.pool_rows(stock, fss.load_watch()),
              note="点击卡片 = 加入 / 移出自动兑换名单（只写本地，不发包）；"
                   "名单里的东西够钱就换，不看保底"),
    ]
    if segment:
        blocks.append(note(
            f"下次刷新：{fss.fmt_refresh(segment.get('next_refresh_ms'))}（每天 20:00）"
            f" ｜ 上次查询 {segment.get('checked_at') or '—'}"
            f" ｜ {fss.describe(segment)}"))
    else:
        blocks.append(note("还没查过神秘商店 —— 点下方「只刷新（不兑换）」拉一次（只读）。"))
    return page("secretshop", "神秘商店", "经营", badge, blocks)


def page_kitchen(doc: object, cat, meta: dict) -> dict:
    kitchen = next((m for m in messages_of(doc) if "kitchenProducts" in m), {})
    canteen = next((m for m in messages_of(doc) if m.get("msg_type") == 477), {})
    products = records(kitchen.get("kitchenProducts"))
    entries = []
    for product in products[:24]:
        entries.append(card(titled(cat, product.get("itemId"), s(product.get("itemName"))),
                            f"{fld('解锁等级', 'unlockLevel')} {s(product.get('unlockLevel'))}",
                            ("制作中", "info") if product.get("produceStatus") else ("未制作", "idle"),
                            [f"{fld('已拥有', 'hasNumber')} {s(product.get('hasNumber'))}",
                             f"{fld('制作次数', 'makeCount')} {s(product.get('makeCount'))}",
                             f"{fld('体力', 'power')} {s(product.get('power'))}"],
                            tip=f"道具ID itemId={s(product.get('itemId'))} ｜ "
                                f"产品实例 productId={s(product.get('productId'))}"))
    rows = [[s(p.get("itemId")), s(p.get("itemName")), item_name(cat, p.get("itemId")),
             s(p.get("unlockLevel")), s(p.get("power")), s(p.get("makeCount")), s(p.get("hasNumber")),
             s(p.get("produceStatus")), fmt_ts(p.get("startProduceTime")), s(p.get("userId")),
             s(p.get("productId"))]
            for p in products]
    return page("kitchen", "厨房 · 餐厅", "经营", f"菜谱 {len(products)}", [
        cards("厨房菜谱", entries),
        table("厨房产物（kitchenProducts，键名是服务端的驼峰式）",
              [fld("道具ID", "itemId"), fld("服务端名", "itemName"), "配置表名（catalog）",
               fld("解锁等级", "unlockLevel"), fld("体力", "power"), fld("制作次数", "makeCount"),
               fld("已拥有", "hasNumber"), fld("生产状态", "produceStatus"),
               fld("开始时间", "startProduceTime"), fld("用户ID", "userId"),
               fld("产品实例ID", "productId")], rows),
        note("餐厅产物列表本次为空（canteenProducts=[]）—— 有数据时会自动多出一张表。"),
    ])
