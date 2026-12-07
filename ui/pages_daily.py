"""日常：每日想你（打卡/纪念日/爱情树）、自动化总表、打卡记录 的页面构建（2026-10-26 P3 从 `welove520.py` 搬出）。

页面 = 纯数据（`dict` 列表），**一个 Qt 控件都不碰**；渲染层在 `welove520.py`。
判据不在这一层：这里只把上游模块算好的东西摆成卡片与表格。
"""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
import re
import time
from pathlib import Path

import checkin_lover as checkin_mod
import farm_ad_reward as far
import farm_signin as fsig
import paths

from ui.panels import (
    _checkin_state,
    _checkin_weeks,
    names,
)

from ui.blocks import (
    card,
    cards,
    fld,
    messages_of,
    note,
    page,
    records,
    s,
    table,
)


def page_checkin(doc: object, cat, meta: dict) -> dict:
    """「每日想你（打卡）」页 —— 数据**不在农场 panorama 里**，走小程序链路。

    来源是 `data/accounts/<id>/checkin_state.json`（`checkin_lover` 落盘）：
    打卡月历 / 连签 / 纪念日 / 爱情树状态都在那一份里，页面只读它、不发包。
    要刷新就点页内的按钮（走操作层：预演 → 确认 → 后台线程发包）。

    为什么单独一页而不是塞进「总览」：这三件事跟农场是**两条链路**
    （`mp` / `tree` 不需要 sig），刷新节奏也完全不同（一天一次 vs 几秒一次）。
    """
    state = _checkin_state(meta)
    today_text = datetime.now().strftime("%Y-%m-%d")

    if not state:
        return page("checkin", "每日想你", "日常", "还没刷新", [
            note("本机还没有这个号的打卡数据（`checkin_state.json` 不存在）。"),
        ])

    user = state.get("user") or {}
    month = state.get("month") or {}
    punch = state.get("punch") or {}
    tree = state.get("tree") or {}
    anniversaries = state.get("anniversaries") or {}
    items = [item for item in (anniversaries.get("items") or []) if isinstance(item, dict)]
    unset = [item for item in (anniversaries.get("unset") or []) if isinstance(item, dict)]

    punched_today = bool(punch.get("punched")) and str(punch.get("today") or "") == today_text
    streak = int(month.get("streak") or 0)
    elapsed = int(month.get("elapsed") or 0)
    punched_days = int(month.get("punched") or 0)
    rate = month.get("rate") or 0

    cards_top = [
        card(fld("今天想你", "punchData[today]"), "已想你" if punched_today else "还没想你",
             ("💘 已打卡", "ok") if punched_today else ("今天还空着", "warn"),
             [(f"打卡时间 {punch.get('at')}" if punch.get("at") else
               ("今天已经想过了（打卡时间没记下）" if punched_today
                else "点下面的「今天想你」补上")),
              f"接口 daily/miss ｜ {punch.get('message') or '—'}"],
             tip="POST /v1/mp/daily/miss（form_id=0）；同一天重复打会回 2205，不当失败"),
        card(fld("连续想你", "punchData 推算"), f"{streak} 天", ("连续中" if streak else "断在今天", "ok" if streak else "idle"),
             [f"本月最长 {int(month.get('best') or 0)} 天",
              (f"昨天为止连续 {int(month.get('streak_before_today') or 0)} 天"
               if not punched_today else f"漏签 {len(month.get('missed') or [])} 天")],
             tip="连签按日期往回数：今天没打卡就是 0，不把「昨天为止」冒充成「连续中」"),
        card(fld("本月打卡", "punched / validDays"), f"{punched_days} / {elapsed} 天", (f"{rate}%", "info"),
             [f"漏签 {len(month.get('missed') or [])} 天"
              + (f"（最近 {month['missed'][-1]}）" if month.get("missed") else ""),
              f"{month.get('year')} 年 {month.get('month')} 月 · "
              f"服务端只给到「今天」这么长"],
             tip="口径：elapsed = 本月已经过去的天数（不是整月天数）"),
        card(fld("在一起", "days_count"), (f"第 {user.get('days_together')} 天"
                        if user.get("days_together") else "—"),
             (user.get("desc") or "纪念日", "info"),
             [f"{user.get('me') or '我'} & {user.get('lover') or '对方'}",
              (f"从 {user.get('since')} 开始" if user.get("since") else "起始日期未填")],
             tip="来自 my/info 的 anni.days_count（不是自己算的）"),
    ]

    # ---- 月历：一周一张卡片（💘 已想你 / ○ 漏签 / · 还没到 / ← 今天）----
    week_rows = _checkin_weeks(month, today_text)
    week_cards = []
    for index, week in enumerate(week_rows, 1):
        filled = [cell for cell in week if cell]
        mark_text = f"这周打卡 {sum(1 for cell in week if cell and cell.get('punched'))} 天"
        line_a = " ｜ ".join(f"{cell['weekday'][1:]} {cell['text']}" if cell else
                              f"{checkin_mod.WEEKDAYS[i][1:]} —" for i, cell in enumerate(week[:4]))
        line_b = " ｜ ".join(f"{cell['weekday'][1:]} {cell['text']}" if cell else
                              f"{checkin_mod.WEEKDAYS[i + 4][1:]} —" for i, cell in enumerate(week[4:]))
        week_cards.append(card(
            f"第 {index} 周（punchData）",
            (f"{filled[0]['day']} ~ {filled[-1]['day']} 日" if filled else "—"),
            (mark_text, "ok" if any(cell and cell.get("punched") for cell in week) else "idle"),
            [line_a, line_b]))
    day_rows = [
        [day.get("date") or "—", day.get("weekday") or "—",
         "💘 想你了" if day.get("punched") else "○ 没想",
         (day.get("char") or "（空）"),
         str((month.get("days_in_month") or 0) - int(day.get("day") or 0))]
        for day in (month.get("days") or []) if not day.get("future")
    ]

    blocks: list[dict] = [
        note(f"最近一次刷新：{state.get('updated_at') or '—'}。"),
        cards("今天的打卡与累计", cards_top),
        cards("本月打卡月历（💘 已想你 ｜ ○ 漏签 ｜ · 还没到 ｜ ← 今天）", week_cards,
              collapsible=True),
        table("本月逐日（原生 punchData 一并列出）",
              [fld("日期", "date"), fld("星期", "weekday"), fld("想你了没", "punched"),
               fld("原生字符", "punchData[i]"), "距月末（倒序下标）"],
              day_rows, collapsible=True),
    ]

    # ---- 纪念日 ----
    if items:
        entries = []
        for item in items:
            left = item.get("days_left")
            passed = item.get("days_passed")
            if left is not None and left >= 0:
                tag = ("就是今天", "warn") if left == 0 else (f"还有 {left} 天", "ok")
            elif passed is not None:
                tag = (f"已过 {passed} 天", "idle")
            else:
                tag = ("日期未填", "idle")
            entries.append(card(
                fld(item.get("desc") or "未命名", "desc"),
                item.get("next") or item.get("date") or "—",
                tag,
                [("生日" if item.get("kind") == "birthday" else "纪念日")
                 + ("（每年一次）" if item.get("annual") else ""),
                 ("覆盖日期生效（checkin_config.json）" if item.get("override") else
                  f"原始：{item.get('raw', {}).get('year') or '—'}-"
                  f"{item.get('raw', {}).get('month') or '—'}-"
                  f"{item.get('raw', {}).get('day') or '—'}")],
                tip="有月日没年份 → 按每年一次算下一次；年份/月日全 0 = App 里还没填"))
        blocks.append(cards("纪念日（一条一张卡片）", entries, collapsible=True))
        blocks.append(table("纪念日明细",
                            [fld("描述", "desc"), fld("类型", "sub_type"),
                             fld("原始日期（服务端）", "year-month-day"),
                             fld("下一次", "next"), fld("还有几天", "days_left"),
                             fld("已过几天", "days_passed")],
                            [[item.get("desc") or "—",
                              "生日" if item.get("kind") == "birthday" else "纪念日",
                              f"{item.get('raw', {}).get('year') or '0'}-"
                              f"{int(item.get('raw', {}).get('month') or 0):02d}-"
                              f"{int(item.get('raw', {}).get('day') or 0):02d}",
                              item.get("next") or "—",
                              s(item.get("days_left")), s(item.get("days_passed"))]
                             for item in items],
                            collapsible=True))
    else:
        blocks.append(note("纪念日：服务端这个号还没有**填过日期**的条目 —— "
                           "在 App 里补上，或在本号的 `checkin_config.json` 里用 "
                           "`anniversary_overrides` 指定日期。"))

    if unset:
        names = "、".join(item.get("desc") or "未命名" for item in unset)
        blocks.append(note(f"App 里还没填日期（{len(unset)} 条）：{names}。"
                           "这些**不编造日期**，也不会出现在倒计时里。"))

    # ---- 爱情树 ----
    if tree:
        needs = []
        if tree.get("needs_water"):
            needs.append("💧需浇水")
        if tree.get("needs_sun"):
            needs.append("☀️需晒太阳")
        if tree.get("lover_needs_water"):
            needs.append("💧对方需浇水")
        if tree.get("lover_needs_sun"):
            needs.append("☀️对方需晒太阳")
        blocks.append(cards("爱情树", collapsible=True, items=[
            card(fld("等级", "level"), f"Lv{s(tree.get('level'))}",
                 (f"阶段 {s(tree.get('stage'))}", "info"),
                 [f"{fld('成长', 'growth')} {s(tree.get('growth'))} / {s(tree.get('next_level_growth'))}"]),
            card(fld("爱心", "hearts"), f"{s(tree.get('hearts'))} / {s(tree.get('heart_capacity'))}",
                 (f"可领 {s(tree.get('heart_left_count'))} 次", "ok"), []),
            card(fld("肥料剩余", "fertilizer_left"), f"{s(tree.get('fertilizer_left'))} 次",
                 ("施肥", "idle"),
                 [f"{fld('连续浇水', 'lasting_days')} 我 {s(tree.get('lasting_days'))} 天 ｜ "
                  f"{tree.get('lover_name') or '对方'} {s(tree.get('lover_lasting_days'))} 天"]),
            card(fld("树状态", "lack_water"), "、".join(needs) if needs else "状态良好",
                 ("要注意", "warn") if needs else ("正常", "ok"), []),
        ]))
        tasks = [task for task in (state.get("tree_tasks") or []) if isinstance(task, dict)]
        if tasks:
            mark = {"success": "✔", "already_done": "✔", "skipped": "·",
                    "ad_limit": "⚠", "condition": "·", "error": "✗"}
            blocks.append(table(
                "爱情树上一次跑的结果（每件事单独成败）",
                [fld("任务", "task"), fld("结果", "status"), fld("说明", "message")],
                [[task.get("task") or "—",
                  mark.get(str(task.get("status")), "✗"),
                  task.get("message") or "—"] for task in tasks]))
    else:
        blocks.append(note("爱情树：还没读过状态。"))

    # ---- 农场签到（sig 链路：与上面的小程序链路不是一套接口）----
    farm = state.get("farm_signin") or {}
    if farm:
        farm_signed = bool(farm.get("signed")) and str(farm.get("today") or "") == today_text
        blocks.append(cards("农场签到（sig 链路 ｜ /v1/game/farm/signin）", collapsible=True, items=[
            card(fld("今天", "record[today].complete"),
                 "已签到" if farm_signed else "还没签",
                 ("✔ 已签", "ok") if farm_signed else ("今天空着", "warn"),
                 [f"服务端 today：{farm.get('today') or '—'}",
                  f"判据更新：{farm.get('synced_at') or farm.get('updated_at') or '—'}"],
                 tip="判据是记录里今天那条 complete=1，不是「发过请求」"),
            card(fld("我的连签", "lasting_days"), f"{s(farm.get('lasting_days'))} 天",
                 ("连签中", "ok"),
                 [f"双人连签（两人当天都签才算）：{s(farm.get('max_cp_lasting_days'))} 天"],
                 tip="连签天数直接用服务端的（断一天它就给 0，自己按日期数容易差一天）"),
            card(fld("对方连签", "lover_lasting_days"), f"{s(farm.get('lover_lasting_days'))} 天",
                 ("对方", "info"), []),
            card(fld("补签卡", "card_count"),
                 f"我 {s(farm.get('card_count'))} / 对方 {s(farm.get('lover_card_count'))}",
                 (f"打折卡剩 {s(farm.get('discount_card_left'))}", "idle"),
                 ["补签要在 App 里选日期，这里只显示数量"]),
        ]))
        grid = fsig.grid_rows(farm)
        if grid:
            blocks.append(table(
                "农场签到记录（8 天双人，日期倒序）",
                [fld("日期", "date"), fld("星期", "weekday"), fld("我", "complete"),
                 fld("对方", "lover_complete"), fld("我连签", "lasting_days"),
                 fld("对方连签", "lover_lasting_days")],
                grid, collapsible=True))
    else:
        blocks.append(note("农场签到：本机还没签过。"))

    # ---- 农场宝箱（判据来自 panorama 的 gift_box，不在开箱接口里）----
    box_segment = state.get("farm_giftbox") or {}
    if box_segment:
        box = box_segment.get("box") or {}
        present = bool(box.get("present"))
        free = bool(box.get("free"))
        opened = int(box_segment.get("opened") or 0)
        exp_total = int(box_segment.get("exp_total") or 0)
        blocks.append(cards("农场宝箱（判据：panorama → msg_type=2.gift_box）", collapsible=True, items=[
            card(fld("场上有没有箱子", "gift_box"),
                 "有宝箱" if present else "没有",
                 ("有", "ok") if present else ("空", "idle"),
                 [f"box_id：{s(box.get('box_id')) if present else '—'}",
                  f"判据更新：{box_segment.get('box_at') or box_segment.get('checked_at') or '—'}"],
                 tip="`gift_box` 为 null / 缺失 = 场上没有箱子；box_id 只是序号（每开一个 +1），"
                     "**不是**「有没有」的判据。点「⟳ 获取最新数据」会用新快照里的 "
                     "`gift_box` 覆盖这里的判据（不必再点一次「查宝箱」）"),
            card(fld("开它要花什么", "cost_rainbow_coin"),
                 "免费（0 彩虹币）" if (present and free) else (
                     f"要 {s(box.get('cost'))} 个彩虹币" if present else "—"),
                 ("可自动开", "ok") if (present and free) else (
                     ("不自动开", "warn") if present else ("—", "idle")),
                 ["本工具**绝不花彩虹币**：cost>0 一律跳过、连尝试都不发"],
                 tip="抓包里 giftbox/open 的 rainbow_coin 就是把这个值原样回传："
                     "0 → 开；3 → 客户端自己会弹窗要人确认"),
            card(fld("上次自动开了", "opened"), f"{opened} 个",
                 (f"+{exp_total} 经验", "info") if opened else ("没开", "idle"),
                 [f"上次开箱：{box_segment.get('checked_at') or '—'}"],
                 tip="每次开完都要重新拉一次全景，才能知道下一个箱子的价格"),
            card(fld("上次怎么停的", "stopped"),
                 {"paid": "遇到收费箱", "none": "场上没箱子",
                  "max": "到了本次上限", "error": "出错"}.get(
                     str(box_segment.get("stopped")), "—"),
                 ("按预期停", "ok") if box_segment.get("stopped") in ("paid", "none")
                 else ("看看日志", "warn"),
                 [f"上次：{str(box_segment.get('message') or '')[:90]}"]),
        ]))
        opens = [one for one in (box_segment.get("opens") or []) if isinstance(one, dict)]
        if opens:
            blocks.append(table(
                "宝箱开箱记录（本次）",
                [fld("box_id", "box_id"), fld("经验", "exp"), fld("时间", "at")],
                [[s(one.get("box_id")), f"+{s(one.get('exp'))}", one.get("at") or "—"]
                 for one in opens],
                collapsible=True))
    else:
        blocks.append(note("农场宝箱：还没查过。"))

    # ---- 农场广告奖励（判据来自 panorama 的 msg_type=172.ad_leftcounts）----
    ad_segment = state.get("farm_ad") or {}
    if ad_segment:
        lefts = far.lefts_of(ad_segment)
        rewards = ad_segment.get("rewards") or {}
        view_left = int(lefts.get("ad_video_left_count") or 0)
        energy_left = int(lefts.get("ad_obtain_accelerate_energy_count") or 0)
        manual_left = sum(int(lefts.get(slot["key"]) or 0)
                          for slot in far.AD_SLOTS if not slot["auto"])
        blocks.append(cards("农场广告奖励（判据：panorama → msg_type=172.ad_leftcounts）", collapsible=True, items=[
            card(fld("随机奖励 · 还剩", "ad_video_left_count"), f"{view_left} 次",
                 ("可自动领", "ok") if view_left else ("今天已领完", "idle"),
                 [f"次数更新：{ad_segment.get('lefts_at') or ad_segment.get('checked_at') or '—'}",
                  "彩虹币 / 仓库物品，随机给"],
                 tip="`/v1/game/farm/ad-video/view`，body 只有一个 play_id。"
                     "次数来自全景的 ad_leftcounts，不用试错。"
                     "**和「总览 · 广告视频剩余」是同一个计数**"
                     "（`msg_type=172.ad_leftcounts` 与 `msg_type=2.ad_video_left_count`，"
                     "实测同值；两边都走 `farm_ad_reward.lefts_of()`）"),
            card(fld("体力 +60 · 还剩", "ad_obtain_accelerate_energy_count"), f"{energy_left} 次",
                 ("可自动领", "ok") if energy_left else ("今天已领完", "idle"),
                 ["一条就是 +60 体力"],
                 tip="`/v1/game/farm/ad-video/obtain/accEnergy`；客户端 play_id 是"
                     "「6 位随机串 + 13 位毫秒」自己拼的"),
            card(fld("上次领了", "claimed"), f"{s(ad_segment.get('claimed'))} 次",
                 (f"+{s(rewards.get('rainbow_coin'))} 彩虹币", "info")
                 if rewards.get("rainbow_coin") else
                 (f"+{s(rewards.get('energy'))} 体力", "info") if rewards.get("energy")
                 else ("没领到", "idle"),
                 [f"上次领奖：{ad_segment.get('checked_at') or '—'}"],
                 tip="每次领奖的奖励都从响应里取（`rainbow_coin_inc` / "
                     "`accelerate_energy_inc` / `142.items`），不按次数估"),
            card(fld("其余广告位 · 合计", "manual"), f"{manual_left} 次",
                 ("需手动", "warn"), ["作物/动物/工厂加速、订单板、刷新"],
                 tip="这些要带具体地块 / 工厂 / 动物 id，属于「对着场上某个目标看广告」，"
                     "本工具不碰"),
        ]))
        slot_rows = [[s(row["name"]), f"{s(row['left'])} 次",
                      "可自动领" if row["auto"] else "需手动（要选目标）",
                      row["desc"]] for row in far.rows(lefts)]
        blocks.append(table(
            "广告位剩余次数（全部 7 类）",
            [fld("广告位", "name"), fld("剩几次", "left"),
             fld("能不能自动", "auto"), fld("说明", "desc")],
            slot_rows, collapsible=True))
        claims = ([{"kind": "随机奖励", **one} for one in (ad_segment.get("views") or [])]
                  + [{"kind": "体力 +60", **one} for one in (ad_segment.get("energies") or [])])
        if claims:
            blocks.append(table(
                "广告奖励领取记录（本次）",
                [fld("类型", "kind"), fld("play_id", "play_id"),
                 fld("拿到", "text"), fld("时间", "at")],
                # 老记录落盘时是 `物品 903006×1`，显示前统一改写成名称（新记录本来就是名称）
                [[one.get("kind"), s(one.get("play_id")),
                  far.rewrite_item_codes(one.get("text")) or "—", one.get("at") or "—"]
                 for one in claims],
                collapsible=True))
    else:
        blocks.append(note("农场广告奖励：还没查过。"))

    if punched_today:
        badge = f"已想你 · 连续 {streak} 天"
    else:
        badge = "今天还没想你"
    return page("checkin", "每日想你", "日常", badge, blocks)


def page_automation(doc: object, cat, meta: dict) -> dict:
    """「自动化」总表（2026-10-26 P1）：**12 条通道一行一条** —— 开没开、判据是什么、
    上次什么时候跑的、今天跑了几轮、现在为什么不动。

    数据来自窗口内存里的通道板（`meta["_lanes"]`，由 `Dashboard.automation_meta()`
    注入）：**0 发包、0 读盘**，就是当前运行态的投影。命令行（`--dump`）没有窗口，
    这一页会说明「要在窗口里看」而不是伪造数字。

    为什么单独一页：开关以前散在 6 个页面里，用户要回答「哪个通道停着」得挨个翻；
    现在一屏看全，而且「现在」这一列就是 `lane_log` 里那句话，不用再去翻日志。
    """
    rows = list((meta or {}).get("_lanes") or [])
    master = (meta or {}).get("_auto_master", True)
    if not rows:
        return page("automation", "自动化", "自动化", "要在窗口里看", [
            note("命令行 `--dump` 没有常驻进程 —— 打开看板即可看到通道实时总表。"),
        ])
    opened = [row for row in rows if row.get("enabled")]
    running = [row for row in rows if row.get("busy")]
    fails = [row for row in rows if row.get("fails")]
    badge = (f"{len(opened)}/{len(rows)} 开"
             + (f" · 在跑 {len(running)}" if running else "")
             + (f" · 失败 {len(fails)}" if fails else "")
             + ("" if master else " · 总控已停"))
    entries = [
        card(fld("总控", "auto_master"),
             "运行中" if master else "已停止",
             ("开", "ok") if master else ("停止", "warn"),
             [f"顶部按钮一键{'停' if master else '启'}全部通道",
              "分开关保持原样，恢复后原样生效"]),
        card(fld("并发", "MAX_PARALLEL"), f"{len(running)}/3 在跑",
             ("忙" if running else "空闲", "info" if running else "idle"),
             ["同组（工厂/补货/订单/养殖/火车）互斥"]),
        card(fld("今日发包", "sends_today"),
             f"{sum(int(row.get('sends') or 0) for row in rows)} 轮",
             ("看上限列", "info"),
             ["上限是**兜底**：订单不限（0 = 一直跑）、农田 300、打卡 2"]),
        card(fld("最近失败", "fails"), f"{len(fails)} 条通道",
             ("看「现在」列" if fails else "没有", "warn" if fails else "ok"),
             [f"{row['label']}：连续 {row.get('fails')} 次" for row in fails[:2]] or ["都正常"]),
    ]
    table_rows = [[
        row.get("label") or "",
        "开" if row.get("enabled") else "关",
        row.get("last") or "还没跑过",
        f"{int(row.get('sends') or 0)} / "
        + (str(int(row.get('cap') or 0)) if int(row.get('cap') or 0) else "不限"),
        row.get("busy") and "正在跑" or (row.get("why") or "—"),
        row.get("trigger") or "",
    ] for row in rows]
    # ---- 写台账 + 数据偏差（2026-10-29）：回答「上次那条写生效没」「我们依据的值错没错」----
    ledger_blocks: list[dict] = []
    pending_info = dict((meta or {}).get("_pending") or {})
    drift_info = dict((meta or {}).get("_drift") or {})
    if pending_info or drift_info:
        ledger_blocks.append(note(
            "**下面两块是「本地 vs 服务端」的对账视图**（都只读库、0 发包）：\n"
            "· **写台账** —— 每次发包前登记「要动哪一行、写前是什么值」。网络超时/被拒时"
            "**不重试**（game 的写接口没有幂等键，重试会双收），而是等下一次新快照对账："
            "那一行变了 = 已生效（landed），没变 = 没生效（lost，可以安全重发）。\n"
            "· **数据偏差** —— 本地依据的值和服务端真实值不一致的每一次。**同一个动作反复出现"
            "偏差 = 判据前提错了**（先修判据，别调阈值）；只出现一两次，多半是数据过期。"))
        pending_rows = list(pending_info.get("rows") or [])
        if pending_rows:
            ledger_blocks.append(table(
                f"写台账（待对账 {int((pending_info.get('counts') or {}).get('pending') or 0)} 条）",
                ["时间", "动作", "目标", "写前指纹", "状态", "说明"], pending_rows,
                note=str(pending_info.get("summary") or ""), collapsible=True))
        else:
            ledger_blocks.append(note(str(pending_info.get("summary") or "写台账：干净")))
        drift_rows = list(drift_info.get("rows") or [])
        if drift_rows:
            ledger_blocks.append(table(
                f"数据偏差（未处理 {int((drift_info.get('counts') or {}).get('open') or 0)} 条）",
                ["时间", "动作", "目标", "字段", "本地 → 服务端", "码"], drift_rows,
                note=str(drift_info.get("summary") or ""), collapsible=True))
        else:
            ledger_blocks.append(note(str(drift_info.get("summary") or "数据偏差：没有未处理的")))
    return page("automation", "自动化", "自动化", badge, [
        cards("总览（0 发包，只读内存）", entries),
        table(f"{len(rows)} 条通道（判定条件 → 现在为什么没动）",
              ["通道", "开关", "上次运行", "今日/上限", "现在", "判据"], table_rows),
    ] + ledger_blocks)
