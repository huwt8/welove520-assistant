"""页面用的**业务小面板**（不含 Qt）：火车车厢 / 订单卡 / 鸟巢 / 市场 / 熊猫 / 小动物 /
养殖的饲料厂 / 果园地形 …… 这一层把「一份报文」算成卡片与表格行，供 `ui/pages_*` 调用。

2026-10-26 P3 从 `welove520.py` 搬出来（依赖闭合：22 个函数、零 Qt 引用）。
判据**不在这里**：本模块只做展示整形，判据仍在上游模块（见 `docs/手册/`）。
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime
from pathlib import Path

import catalog as catalog_mod
import checkin_lover as checkin_mod
import factory_lover as factory_mod
import feed_lover_animals as animals_mod
import farm_ad_reward as far
import farm_giftbox as fgb
import farm_market as fmkt
import farm_npc_order as fnpc
import farm_panda as fpd
import farm_terrain as fter
import order_lover as order_mod
import plant_lover_crops as pl
import paths
import store_policy as sp
import lover_db as db_mod
import lover_tick as tick_mod
import response_tables as tables_mod

from ui.blocks import (
    MAX_CARD_LINES, MAX_TABLE_ROWS, TABLE_AUTO_FOLD_ROWS, TONE,
    card, cards, fld, fmt_dur, fmt_left, fmt_ts, glossary, item_name, kv, kv_pairs,
    messages_of, note, num, page, records, s, table, titled, todo_block,
)


def _animal_source(doc: object, meta: dict) -> tuple[list[dict], list[dict], str]:
    """养殖页的**唯一取数口** → `(栏行, 动物行, 来源说明)`。

    以前兽栏卡片读的是加载时那份报文，而「逐栏操作」读的是库 —— 喂过一轮之后，
    报文里的 `last_feed_time` 还是旧的，于是卡片说「可采集」、操作行说「生产中」。
    现在两处都走这里：库是最新状态（`update_row` 已经把回写同步进原始 JSON），
    只有「打开的是别的报文文件」时才退回报文，并把来源写进说明里。
    """
    store = _ctx_store(meta)
    if _same_snapshot(store, doc, meta):
        snapshot_id = meta.get("snapshot_id") if meta.get("from_db") else None
        yards, animals = animals_mod.animal_rows(store, snapshot_id)
        label = f"库·快照#{snapshot_id or (store.current_snapshot() or {}).get('id')}"
        return yards, animals, label
    yards = records(next((m.get("yards") for m in messages_of(doc) if "yards" in m), []))
    animals: list[dict] = []
    for yard in yards:
        for animal in records(yard.get("animals")):
            animals.append({**animal, "yard_id": yard.get("id"),
                            "yard_item_id": yard.get("item_id"),
                            "yard_x": yard.get("x"), "yard_y": yard.get("y")})
    return yards, animals, "报文"


def _checkin_state(meta: dict) -> dict:
    """「每日想你」落盘状态（页面共用）：`meta["_checkin"]` 优先（自检注入），否则读文件。

    抽出来是因为鸟巢 / 市场 / 小动物 / 火车拆成独立页后都要读同一份
    `checkin_state.json` —— 各自 `load_state()` 会重复读盘，且自检注入不进去。
    """
    state = (meta or {}).get("_checkin") if isinstance(meta, dict) else None
    if isinstance(state, dict):
        return state
    return checkin_mod.load_state()


def _checkin_weeks(month: dict, today_text: str) -> list[list[dict | None]]:
    """本月逐日 → 「一周一行」的卡片数据（周一..周日，空格为 `None`）。

    只做排版，不做判定：`punched` / `future` 全部是 `checkin_lover.analyze()` 算好的。
    """
    days = month.get("days") or []
    if not days:
        return []
    try:
        first_weekday = datetime.strptime(str(days[0].get("date") or ""),
                                          "%Y-%m-%d").weekday()
    except ValueError:
        first_weekday = 0
    weeks: list[list] = []
    for day in days:
        number = int(day.get("day") or 0)
        if not number:
            continue
        try:
            weekday = datetime.strptime(str(day.get("date") or ""), "%Y-%m-%d").weekday()
        except ValueError:
            continue
        row = (number - 1 + first_weekday) // 7
        while len(weeks) <= row:
            weeks.append([None] * 7)
        mark = "💘" if day.get("punched") else ("·" if day.get("future") else "○")
        text = f"{number:02d}{mark}" + ("←" if day.get("date") == today_text else "")
        weeks[row][weekday] = {"text": text, "day": number,
                               "weekday": checkin_mod.WEEKDAYS[weekday],
                               "punched": bool(day.get("punched"))}
    return [week for week in weeks if any(week)]


def _ctx_store(meta: dict):
    """从 `meta` 里取操作层上下文里的库连接（`build_pages` 会塞进来）。"""
    ctx = (meta or {}).get("_ctx")
    return getattr(ctx, "store", None)


def _feed_factory_blocks(doc: object, cat, meta: dict) -> list[dict]:
    """养殖页的**饲料厂**区块（2026-10-19 从「工厂」页搬过来）。

    为什么搬：饲料是养殖的专属上游 —— 一锅 3 份、一份喂一只，缺多少由「空闲动物数」
    决定。放在工厂页时，要看「饲料还剩几份 / 厂里在产几锅」得来回切两页；
    搬到养殖页后「能喂几只 → 缺几份 → 厂里在产几锅」在同一屏里能对上。

    2026-10-31 用户口径：删「饲料厂队列明细（factories[].products 拍平）」与
    「饲料库存（货仓 category 2）」两张表 —— 只留饲料厂卡片（队列/可收一眼看完），
    逐厂操作（收完工 / 排产）在养殖页下方的操作区。

    只读快照（`factories[]`），不发包。
    """
    factories = [f for f in records(next((m.get("factories") for m in messages_of(doc)
                                          if "factories" in m), []))
                 if animals_mod.is_feed_factory(f.get("item_id"))]
    blocks: list[dict] = []
    if factories:
        entries = []
        for factory in factories:
            products = records(factory.get("products"))
            ready = [p for p in products if factory_mod.is_ready_product(p)]
            capacity = int(num(factory.get("capacity")) or 0)
            lines = []
            for product in products[:MAX_CARD_LINES]:
                mark = ("✔ 可收（一锅 3 份）" if factory_mod.is_ready_product(product)
                        else fmt_left(factory_mod.product_left_ms(product)))
                lines.append(f"{titled(cat, product.get('item_id'))} ｜ {mark}")
            for _slot in range(max(0, capacity - len(products))):
                lines.append("（空槽）")
            tag = (("可收 %d 锅" % len(ready), "ok") if ready
                   else (f"在产 {len(products)} 锅", "info") if products
                   else ("空闲", "idle"))
            entries.append(card(
                "饲料厂" + (f" #{s(factory.get('id'))}" if factory.get("id") is not None else ""),
                f"队列 {len(products)}/{capacity or '?'} ｜ 每锅 3 份", tag,
                lines or ["（队列空）"],
                tip=f"工厂实例 id={s(factory.get('id'))} ｜ 产物 203001…203005（鸡/牛/羊…饲料）"
                    f" ｜ 等级 level={s(factory.get('level'))} ｜ 一锅 quantity=3 份"))
        blocks.append(cards(
            "饲料厂（养殖的上游 · 一锅 3 份、一份喂一只）", entries))
    return blocks


def _market_blocks(state: dict) -> list[dict]:
    """市场板块（`farm_market` 段）—— 原「每日想你」页第 7 行，现已独立成页。"""
    blocks: list[dict] = []
    # ---- 农场市场（刷新点来自 market/query 的 next_refresh_time / 按名单买）----
    market_segment = state.get("farm_market") or {}
    market_watch = fmkt.load_watch()
    if market_segment:
        market_items = market_segment.get("items") or []
        market_live = [item for item in market_items if not item.get("sold_out")]
        gold_before = market_segment.get("gold_before")
        buys = market_segment.get("buys") or []
        spent = int(market_segment.get("gold_spent") or 0)
        keep_gold = int(market_watch.get("min_gold_keep") or 0)
        blocks.append(cards("农场市场（刷新点 = market/query 的 next_refresh_time）", [
            card(fld("下次刷新", "next_refresh_time"),
                 fmkt.refresh_text(market_segment.get("next_refresh_ms")),
                 (fmkt.refresh_in(market_segment.get("next_refresh_ms")), "info"),
                 ["服务端给的固定刷新点 —— 不猜周期，到点才查"],
                 tip="37097 查询发生在 21:48，服务端回 1792422000000 = 当天 23:00 整；"
                     "21:50 买完再查这个值没变 → 刷新点是全局固定的，与买没买无关"),
            card(fld("金币余额（gold_coin）", "msg_type=2.gold_coin"),
                 f"{s(gold_before)}" if gold_before is not None else "—",
                 (f"下限 {keep_gold}" if keep_gold else "不限下限", "info"),
                 [("读不到余额时一格都不买" if gold_before is None
                   else f"买完约 {s(market_segment.get('gold_after'))}")],
                 tip="余额来自 /v1/game/farm/panorama 的 msg_type=2.gold_coin；"
                     "不拿本地缓存的花钱"),
            card(fld("名单", "market_watch.json"), f"{len(market_watch.get('items') or [])} 种",
                 ("自动买：开" if market_watch.get("enabled") else "自动买：关",
                  "ok" if market_watch.get("enabled") else "idle"),
                 ["名单顺序 = 优先级；空名单 = 一格都不买"],
                 tip="在本页下方那一行「物品」里选货架上的物品，点「加入名单」即可；"
                     "金币下限在同行的输入框里改，改完自动保存"),
            card(fld("上次购买", "market/buy"), f"{len(buys)} 格",
                 (f"{spent} 金币", "ok") if spent else ("没买", "idle"),
                 [f"检查时间：{market_segment.get('checked_at') or '—'}"],
                 tip="`buy` 的参数 `id` 是货架槽位号（1~5），不是 item_id；"
                     "`coin` 是那一格的总价（37183：3 件大豆 = 9 币）"),
        ]))
        blocks.append(table(
            f"货架（共 {len(market_items)} 格，{len(market_live)} 格在售）",
            [fld("槽位", "id"), fld("物品", "item_id"), fld("件数", "count"),
             fld("总价（币）", "coin"), fld("单价（币）", "unit_coin"),
             fld("这轮结果", "buys[] / skips[]")],
            [[s(row["slot"]), f"{row['name']}（{s(row['item_id'])}）",
              s(row["count"]), s(row["coin"]), s(row["unit_coin"]), row["state"]]
             for row in fmkt.rows(segment=market_segment)],
            collapsible=True))
        watch_items = market_watch.get("items") or []
        if watch_items:
            blocks.append(table(
                f"购买名单（{len(watch_items)} 种，按优先级排序；"
                "名单顺序 = 钱不够时先买谁）",
                [fld("物品", "item_id"), fld("名字", "name"),
                 fld("总价上限（币）", "max_coin")],
                [[s(entry["item_id"]), entry.get("name") or fmkt.item_label(entry["item_id"]),
                  s(entry.get("max_coin")) if entry.get("max_coin") else "不限"]
                 for entry in watch_items],
                collapsible=True))
        if buys:
            blocks.append(table(
                "市场购买记录（本次）",
                [fld("槽位", "slot"), fld("物品", "item_id"), fld("件数", "count"),
                 fld("花掉（币）", "gold_cost"), fld("时间", "at")],
                [[s(one.get("slot")), f"{one.get('name')}（{s(one.get('item_id'))}）",
                  s(one.get("count")), s(one.get("gold_cost")), one.get("at") or "—"]
                 for one in buys],
                collapsible=True))
    else:
        blocks.append(note("农场市场：还没查过。"))

    return blocks


def _npc_blocks(state: dict) -> list[dict]:
    """小动物订单板块（`farm_npc` 段）—— 原「每日想你」页第 8 行，现已独立成页。"""
    blocks: list[dict] = []
    # ---- 农场小动物找物品（订单池 = panorama messages[2] 的 msg_type=16 / 按名单完成或取消）----
    npc_segment = state.get("farm_npc") or {}
    npc_watch = fnpc.load_watch()
    if npc_segment:
        npc_orders = npc_segment.get("orders") or []
        npc_arrived = [one for one in npc_orders if one.get("arrived")]
        npc_waiting = [one for one in npc_orders if not one.get("arrived")]
        npc_done = npc_segment.get("completed") or []
        npc_refused = npc_segment.get("refused") or []
        blocks.append(cards("小动物找物品（订单池 = panorama 的 messages[2] / msg_type=16）", [
            card(fld("订单池", "msg_type=16.orders"), f"{len(npc_orders)} 单",
                 (f"{sum(int(one.get('total_items') or 0) for one in npc_orders)} 件货", "info"),
                 ["不额外发查询：订单池就在全景里"],
                 tip="panorama 的 `messages[2]` 就是 `msg_type=16.orders`；"
                     "同一份全景的 `msg_type=3` 还给出仓库库存，所以一轮只要 1 条只读请求"),
            card(fld("已到场", "appear_left_time <= 0"),
                 f"{len(npc_arrived)} 单",
                 (f"{len(npc_waiting)} 单等小动物", "idle" if npc_waiting else "info"),
                 ["只有到场的单能完成 / 取消"],
                 tip="`appear_left_time` 是**还有多久到场**：>0 时 complete 与 refuse 都回 20095"
                     "（实测两单都这样）；客户端 NPCManager.tick() 到点才 initNPC"),
            card(fld("名单", "npc_order_watch.json"),
                 f"{len(npc_watch.get('items') or [])} 种",
                 ("自动处理：开" if npc_watch.get("enabled") else "自动处理：关",
                  "ok" if npc_watch.get("enabled") else "idle"),
                 ["名单内完成 / 名单外取消；空名单 = 一单都不动"],
                 tip="默认 mode=all：订单要的每一样都在名单里才完成；"
                     "`rainbow_coin` 恒为 0，缺货在本地就拦下，绝不花彩虹币补齐"),
            card(fld("上次处理", "npc/order/complete · refuse"),
                 f"{len(npc_done)} 完成",
                 (f"{len(npc_refused)} 取消", "ok" if npc_done else "idle"),
                 [f"+{int(npc_segment.get('gold_inc') or 0)} 金币"
                  f" / +{int(npc_segment.get('exp_inc') or 0)} 经验",
                  f"检查时间：{npc_segment.get('checked_at') or '—'}"],
                 tip="完成 / 取消后服务端立刻补一单到同槽位（回执 msg_type=17/18 带回）；"
                     "一轮只处理开局快照，新单留到下一轮"),
        ]))
        blocks.append(table(
            f"订单（共 {len(npc_orders)} 单，{len(npc_arrived)} 单已到场）",
            [fld("槽位", "slot"), fld("订单号", "order_id"), fld("需求", "items[]"),
             fld("件数", "total_items"), fld("金币", "coin"), fld("经验", "exp"),
             fld("小动物到场", "time"), fld("仓库", "stock"),
             fld("这轮结果", "completed[] / refused[]")],
            [[s(row["slot"]), s(row["order_id"]), row["item_text"], s(row["count"]),
              s(row["coin"]), s(row["exp"]),
              f"{row.get('appears') or '—'}（{row.get('wait') or '—'}）",
              row["stock"], row["state"]]
             for row in fnpc.rows(segment=npc_segment)],
            collapsible=True))
        npc_watch_items = npc_watch.get("items") or []
        if npc_watch_items:
            blocks.append(table(
                f"小动物订单名单（{len(npc_watch_items)} 种）",
                [fld("物品", "item_id"), fld("名字", "name"), "处理（mode）"],
                [[s(entry["item_id"]), entry.get("name") or fnpc.item_label(entry["item_id"]),
                  "这单要的货全在名单里 → 完成" if npc_watch.get("mode") == "all"
                  else "只要有一样在名单里 → 完成"]
                 for entry in npc_watch_items],
                collapsible=True))
        if npc_done or npc_refused:
            blocks.append(table(
                "小动物订单处理记录（本次）",
                [fld("结果", "completed[] / refused[]"), fld("槽位", "slot"),
                 fld("订单号", "order_id"),
                 fld("需求", "items[]"), fld("收益 / 原因", "gold_inc / why"),
                 fld("补的新单", "orders[0]"), fld("时间", "at")],
                [["✔ 完成", s(one.get("slot")), s(one.get("order_id")),
                  one.get("item_text"),
                  f"+{one.get('gold_inc') or 0} 金币 +{one.get('exp_inc') or 0} 经验",
                  s(one.get("new_order_id")), one.get("at") or "—"]
                 for one in npc_done]
                + [["✘ 取消", s(one.get("slot")), s(one.get("order_id")),
                    one.get("item_text"), one.get("why") or "—",
                    s(one.get("new_order_id")), one.get("at") or "—"]
                   for one in npc_refused],
                collapsible=True))
    else:
        blocks.append(note("小动物找物品：还没查过。"))

    return blocks


def _panda_blocks(state: dict) -> list[dict]:
    """熊猫侦探社板块（`farm_panda` 段）—— 雇佣 / 睡觉 / 待买结果 / 报价 / 名单。

    判据全部来自 `panorama` 的 `msg_type=29`：`hire_left_time`（剩余雇佣）、
    `sleep_left_time`（还要睡多久）、`findItemLeftTime`（结果过期**绝对时刻**，
    `-2` = 没有）、`panda_card_left_count`（雇佣卡）。所以一轮只要一条只读请求。
    """
    blocks: list[dict] = []
    segment = state.get("farm_panda") or {}
    if not segment:
        blocks.append(note("熊猫侦探社：还没查过。"))
        return blocks

    info = segment.get("info") or {}
    watch = fpd.load_watch()
    target = fpd.target_item(watch)
    offers = segment.get("offers") or []
    bought = segment.get("bought") or {}
    hired = bool(info.get("hired"))
    sleeping = bool(info.get("sleeping"))
    has_result = bool(info.get("has_result"))
    if not hired:
        state_text, state_tone, state_chip = "未雇佣", "warn", "未雇佣"
    elif sleeping:
        state_text, state_tone, state_chip = (
            f"睡觉中（{fpd.fmt_duration(info.get('sleep_left_ms'))}后醒）", "idle", "睡觉中")
    elif has_result:
        state_text, state_tone, state_chip = (
            f"有结果待买（{len(offers)} 档）", "ok", "待买")
    else:
        state_text, state_tone, state_chip = "可以寻找", "info", "可寻找"

    blocks.append(cards("熊猫侦探社（判据：panorama → msg_type=29）", [
        card(fld("雇佣", "hire_left_time / panda_card_left_count"),
             (f"已雇佣 · 剩 {fpd.fmt_duration(info.get('hire_left_ms'))}" if hired else "未雇佣"),
             ("在岗", "ok") if hired else ("未雇佣", "warn"),
             [f"{fld('剩余雇佣', 'hire_left_time')} {fpd.fmt_duration(info.get('hire_left_ms'))}"
              + (f"（到 {fpd.fmt_clock(info.get('hire_end_ms'))}）" if info.get("hire_end_ms") else ""),
              f"{fld('累计雇佣', 'hire_count')} {s(info.get('hire_count'))} 次",
              f"{fld('雇佣卡', 'panda_card_left_count')} {s(info.get('cards'))} 张"],
             tip="判据：`hire_left_time > 0` 或 `panda_card_left_count > 0` = 已雇佣。"
                 "**绝不自动雇佣** —— `panda/hire` 花彩虹币（"
                 "1 天 15 / 5 天 60 / 10 天 100），只在页面上手动点那一个按钮。"),
        card(fld("现在", "sleep_left_time / findItemLeftTime"), state_text,
             (state_chip, state_tone),
             [f"{fld('还要睡', 'sleep_left_time')} {fpd.fmt_duration(info.get('sleep_left_ms'))}"
              + (f"（{fpd.fmt_clock(info.get('wake_at_ms'))} 醒）" if info.get("wake_at_ms") else ""),
              f"{fld('结果过期', 'findItemLeftTime')} "
              + (f"{fpd.fmt_clock(info.get('result_deadline_ms'))}"
                 f"（剩 {fpd.fmt_duration(info.get('result_left_ms'))}）"
                 if has_result else "没有结果（-2）")],
             tip="`sleep_left_time` 是**买完之后**要睡多久（`buy` 回执 7200000 = 2 小时），"
                 "不是 find 的冷却；`findItemLeftTime` 是结果的**绝对过期时刻**"
                 "（op_time + 3 小时），不买就白找了。所以这里不写死 2 小时，"
                 "每轮按服务端给的剩余量算醒来时刻。"),
        card(fld("上次买", "msg_type=31 + 103.gold_cost"),
             (f"{s(bought.get('count'))} 件 / {s(bought.get('coin'))} 金币" if bought else "还没买过"),
             ("买到了", "ok") if bought else ("无记录", "idle"),
             [f"{fld('那一档', 'only_id')} {s(bought.get('id'))}"
              + (f"（{bought.get('name') or fpd.item_label(bought.get('item_id'))}）" if bought else ""),
              f"单价 {s(bought.get('unit'))} 金币/件 ｜ {bought.get('at') or '—'}",
              ("入库：" + "、".join(f"{fpd.item_label(one.get('item_id'))}×{one.get('count')}"
                                    for one in bought.get("items") or []
                                    if isinstance(one, dict))) if bought.get("items") else ""],
             tip="`panda/buy` 的参数是**那一档的 `id`**（`only_id`），不是 `item_id`；"
                 "回执里 `msg_type=31.sleep_left_time` 说明接下来要睡多久，"
                 "`msg_type=102` 才是真入库的那几件。"),
        card(fld("名单", "panda_watch.json"),
             f"{len(watch.get('items') or [])} 种",
             ("自动寻找：开" if watch.get("auto_find") else "自动寻找：关",
              "ok" if watch.get("auto_find") else "idle"),
             [(f"目标：{fpd.item_label(target)}" if target
               else "目标：空 —— **什么都不找**（找物要花钱，必须有目标）"),
              f"单档限价：{watch.get('max_coin') or '不限'} ｜ "
              f"自动购买：{'开' if watch.get('auto_buy') else '关'}",
              f"可选物品：{len(fpd.findable_items())} 件（配表全表 —— 绑定工具 / 家具 / "
              f"鱼 / 木材 / 素材都在，`find` 只认 item_id）"],
             tip="⚠ 与火车的「空 = 不限」相反：**空名单 = 什么都不找**。"
                 "`find` 本身免费，但买下报价要花金币，所以让人显式选一件。"),
    ]))

    blocks.append(table(
        (f"搜寻报价（{len(offers)} 档，按数量降序 —— 买**数量最多**那档）" if offers
         else "搜寻报价（这次没有结果）"),
        [fld("档位", "items[i]"), fld("档位ID", "id"), fld("物品", "item_id"),
         fld("数量", "count"), fld("总价", "coin"), fld("单价", "coin/count"),
         fld("会买哪档", "plan_buy.pick")],
        [[str(row["index"]), s(row["id"]), row["item"], s(row["count"]), s(row["coin"]),
          s(row["unit"]), row["best"]] for row in fpd.offer_rows(segment)],
        collapsible=True))

    rows = [[s(one["item_id"]), one["name"], "这一轮要找它" if one.get("target") else ""]
            for one in fpd.watch_rows(watch)]
    if rows:
        blocks.append(table(f"寻找名单（{len(rows)} 种，目前找："
                            f"{fpd.item_label(target) if target else '（空）'}）",
                            [fld("物品", "item_id"), fld("名字", "name"),
                             fld("这一轮", "target_item_id")],
                            rows, collapsible=True))
    else:
        blocks.append(note("寻找名单是空的。"))

    if segment.get("errors"):
        blocks.append(table("上一轮报错", [fld("错误", "errors[]")],
                            [[s(one)] for one in segment["errors"]],
                            collapsible=True))
    return blocks


def _same_snapshot(store, doc: object, meta: dict) -> bool:
    """这份 doc 是不是「库里的当前快照」（或它的一份旧副本）。

    是 → 养殖页直接用库里的表（**含写操作回写后的最新值**）；
    不是（用户手工打开的旧报文）→ 老老实实按报文渲染，免得张冠李戴。
    """
    if store is None:
        return False
    if meta.get("from_db"):
        current = (store.current_snapshot() or {}).get("id")
        return meta.get("snapshot_id") in (None, current)
    snap = store.current_snapshot() or {}
    digest = snap.get("digest")
    if not digest:
        return False
    try:
        return db_mod.doc_digest(doc) == digest
    except Exception:  # noqa: BLE001 —— 算不出来就当不是（退回报文更安全）
        return False


def account_of(doc: object) -> dict:
    """从第一条带 `name`/`level` 的段里取账号信息（farm_base）。"""
    for message in messages_of(doc):
        if "name" in message and "level" in message:
            return {
                "farm_name": message.get("name"),
                "level": message.get("level"),
                "level_exp": message.get("level_exp"),
                "total_exp": message.get("total_exp"),
                "gold_coin": message.get("gold_coin"),
                "my_id": message.get("male_id"),
                "lover_id": message.get("female_id"),
                "farm_id": message.get("official_farm_id"),
                "lover_online": message.get("lover_online"),
            }
    return {}


def ad_video_now(meta: dict, doc_value: object) -> tuple[object, str]:
    """总览「广告视频剩余」该写几 —— 快照值 vs 本机刚读到的值，取**更新的那个**。

    同一个计数在两处露头：`panorama.msg_type=2.ad_video_left_count`（总览读它）
    与 `msg_type=172.ad_leftcounts.ad_video_left_count`（每日想你读它，落进
    `farm_ad.lefts_now`）。取数时两边一起更新，但**领完广告不会自动重取数据** ——
    于是「领完 4 次」之后，总览还写着 4、每日想你写 0，两页对不上。
    这里按时间戳取新的那份，并注明来源（看历史快照时仍然显示那份快照的值）。

    返回 `(次数, 来源说明)`。
    """
    segment = _checkin_state(meta).get("farm_ad") or {}
    lefts = far.lefts_of(segment)
    value = lefts.get("ad_video_left_count")
    if value is None:
        return doc_value, "这份快照"
    stamp = str(segment.get("lefts_at") or segment.get("checked_at") or "").strip()
    try:
        at_ms = int(datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
    except ValueError:
        return doc_value, "这份快照"
    if at_ms <= report_time_ms(meta):
        return doc_value, "这份快照"
    return int(value), f"本机 {stamp}（比这份快照新）"


def crop_state(item: dict, base_ms: int | None = None) -> dict:
    """地块成熟判定 —— 依据服务端的 `left_time`。

    `left_time` = **距成熟的剩余毫秒**，只在已种植的地块上出现（空地没有这个字段）：
    `>0` 生长中、`<=0` 已过成熟时刻（可直接收获）。等价关系是
    `plant_time + 生长时长 == 报文时刻 + left_time`，用同一块地跨多次抓包交叉验证过
    （甘蔗 201004 的时长 = 1,800,000 ms = 30 分钟，三份实时快照都对得上）。
    另有 `product_status` 状态码，但它本次恒为 0，判成熟以 `left_time` 为准。

    返回 `{"planted", "ripe", "tone", "label", "verdict", "left_text", "left_raw",
    "mature_text"}` —— 卡片与表格共用同一份判定，避免两处口径打架。
    """
    base = int(base_ms if base_ms is not None else now_ms())
    crop = num(item.get("plant_item_id"))
    left = num(item.get("left_time"))
    state = {"planted": False, "ripe": False, "tone": "idle",
             "label": "可种植", "verdict": "空地（plant_item_id<=0）",
             "left_text": "—", "left_raw": "—", "mature_text": "—"}
    if crop is None or crop <= 0:
        return state
    state.update(planted=True, tone="warn", label="已种植",
                 verdict="已种植（本段没有 left_time 字段）")
    if left is None:
        return state
    left_ms = int(left)
    state["left_raw"] = str(left_ms)
    # 到期时刻必须用**真实成熟时刻**：`left_time` 是相对「那次写入」的剩余量，
    # 而我们的种植回写会把 left_time 写成「刚种满时长」，此时快照可能已是几十分钟前的 ——
    # 直接 base + left 会显示成「早已成熟」。故统一走 lover_tick 的锚点口径。
    try:
        due = tick_mod.field_mature_ms(item, base)
    except Exception:  # noqa: BLE001 —— 计时模块不可用时退回老口径
        due = base + left_ms
    if due is None:
        due = base + left_ms
    remain = int(due) - now_ms()
    state["due_ms"] = int(due)
    if left_ms <= 0 or remain <= 0:
        state.update(ripe=True, tone="ok", label="★ 已成熟",
                     verdict=(f"已成熟（left_time={left_ms}）" if left_ms <= 0
                              else f"按真实成熟时刻已到点（{fmt_ts(due)}）"),
                     left_text=f"已成熟 · 超时 {fmt_dur(-remain)}（{fmt_ts(due)} 成熟）")
    else:
        state.update(tone="info", label="生长中",
                     verdict=f"生长中（还剩 {fmt_dur(remain)}，{fmt_ts(due)} 成熟）",
                     left_text=f"生长中 · 剩余 {fmt_dur(remain)}（{fmt_ts(due)} 成熟）")
    state["mature_text"] = fmt_ts(due)
    return state


def field_stats(fields: list[dict], base_ms: int) -> dict:
    """农田汇总：成熟 / 生长中 / 空地 / 已种植但没给 left_time。

    口径与 `crop_state` 完全一致（都从这里走），所以总览页与农田页的数字不会打架。
    """
    stats = {"total": len(fields), "ripe": 0, "growing": 0, "empty": 0, "no_left": 0,
             "planted": 0}
    for item in fields:
        state = crop_state(item, base_ms)
        if not state["planted"]:
            stats["empty"] += 1
        elif state["ripe"]:
            stats["ripe"] += 1
        elif num(item.get("left_time")) is None:
            stats["no_left"] += 1
        else:
            stats["growing"] += 1
        stats["planted"] += 1 if state["planted"] else 0
    return stats


def fmt_ago(value: object, dash: str = "—") -> str:
    """时间戳 → `3 小时 12 分前`。"""
    milliseconds = num(value)
    if milliseconds is None or milliseconds <= 0:
        return dash
    seconds = milliseconds / 1000 if milliseconds > 1e11 else milliseconds
    delta = time.time() - seconds
    if delta < 0:
        return "刚刚"
    return fmt_dur(delta * 1000) + "前"


def named_items(cat, items: object, sep: str = "、", limit: int = 24) -> str:
    """同 `names()`，但每条都带原生 ID：`玉米#201002×2`（卡片里也要能对回 JSON）。"""
    rows = records(items)
    if not rows:
        return names(items, sep=sep, limit=limit)
    parts = [f"{item_name(cat, row.get('item_id'))}#{s(row.get('item_id'))}×{s(row.get('count'))}"
             for row in rows[:limit]]
    if len(rows) > limit:
        parts.append(f"…（共 {len(rows)} 条）")
    return sep.join(parts)


def names(items: object, sep: str = "、", limit: int = 24) -> str:
    """`[{item_id,count}]` → `玉米×2、小麦×15`（超越 limit 条折叠）。"""
    text = catalog_mod.format_items(items, sep=sep)
    if isinstance(items, list) and len(items) > limit:
        head = catalog_mod.format_items(items[:limit], sep=sep)
        return f"{head} …（共 {len(items)} 条）"
    return text


def now_ms() -> int:
    return int(time.time() * 1000)


def report_time_ms(meta: dict) -> int:
    """报文时刻（毫秒）：库里存的 `taken_ms` → `taken_at` → 响应头 `Date` → 文件 mtime → 现在。

    有它「预计成熟时刻」在**读历史快照**时才不会跟着 now 漂移。
    """
    stamp = num(meta.get("taken_ms"))
    if stamp and stamp > 0:
        return int(stamp)
    for key in ("taken_at", "created_at"):
        text = str(meta.get(key) or "").strip()
        if not text:
            continue
        try:
            return int(datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
        except ValueError:
            continue
    date_text = str(meta.get("date") or "").strip()
    if date_text:
        try:
            from email.utils import parsedate_to_datetime

            stamp_dt = parsedate_to_datetime(date_text)
            if stamp_dt is not None:
                return int(stamp_dt.timestamp() * 1000)
        except (TypeError, ValueError, OverflowError):
            pass
    path = str(meta.get("path") or "")
    if path:
        try:
            return int(Path(path).stat().st_mtime * 1000)
        except OSError:
            pass
    return now_ms()


def terrain_summary(*, trees: list[dict] | None = None, bushes: list[dict] | None = None,
                    hives: list[dict] | None = None,
                    stock: dict | None = None) -> dict:
    """果园花圃的**计数**（果树 / 花丛 / 蜂箱各多少、几棵能收、几棵待复活……）。

    2026-10-30 用户要求：「删除果树一棵树一张卡片部分，把所有果树花丛做成逐棵操作那种
    每行显示状态 + 操作」。所以这里**不再画任何区块** —— 一棵/一丛/一只一行、
    状态与按钮都在同一行，由操作层 `lover_actions._orchard_ops()` 出（`farm_terrain.view()`
    出判据，与操作按钮同一份口径）。这一层只留页首那一行数字汇总。

    计数口径全部来自 `farm_terrain.views()`；没有地形时各项为 0。
    """
    out = {"tree": 0, "tree_ready": 0, "tree_withered": 0, "tree_revive": 0,
           "bush": 0, "bush_dead": 0, "bush_alive": 0, "bush_revive": 0,
           "hive": 0, "hive_ready": 0, "hive_honey": 0}
    trees = fter.views(fter.KIND_TREE, list(trees or []), stock=stock)
    bushes = fter.views(fter.KIND_BUSH, list(bushes or []), stock=stock)
    hives = fter.views(fter.KIND_HIVE, list(hives or []), stock=stock)
    out["tree"] = len(trees)
    out["tree_ready"] = sum(1 for one in trees if one["can_harvest"])
    out["tree_withered"] = sum(1 for one in trees if one["withered"])
    out["tree_revive"] = sum(1 for one in trees if one["can_revive"])
    out["bush"] = len(bushes)
    out["bush_dead"] = sum(1 for one in bushes if one["withered"])
    out["bush_alive"] = out["bush"] - out["bush_dead"]
    out["bush_revive"] = sum(1 for one in bushes if one["can_revive"])
    out["hive"] = len(hives)
    out["hive_ready"] = sum(1 for one in hives if one["can_harvest"])
    out["hive_honey"] = sum(int(one.get("honey") or 0) for one in hives)
    return out
