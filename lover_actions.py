#!/usr/bin/env python3
"""恋人空间 · 操作层 —— 把「写操作」变成可预演、可确认、可在界面上一键执行的动作。

为什么要单独有这一层
------------------
收获（`harvest_lover_crops.py`）与种植（`plant_lover_crops.py`）各自都是完整可用的脚本。
界面要「点按钮就种地/收获」时，最忌讳的是**在界面里再写一遍**请求拼装与回写 ——
两份实现必然漂移，而签名键顺序、`farmlands` 紧凑 JSON、`last_interval=1`、
收获后 `left_time` **删键**/种植后 **加键**、幂等键 `crops-<动作>:<op_time>` 这些细节，
错一处就是脏数据（甚至风控）。

所以这一层只做三件事，其它**全部调用那两个脚本的既有函数**（单一实现，永不分叉）：

1. `ACTION` 规范化 —— 把「要做什么」写成一个纯 dict：`{"id": "harvest.ripe", "params": {...}}`；
2. `build_preview()` —— 算清「将要发生什么」：选地 → 前置校验 → 逐条新 ts / 新签名 →
   预期效果，**绝不发包**（不引用 `post_raw`，自检里有结构性断言）；
3. `execute()` —— 确认后真发：`verify_batch` → `send_batch` → 解析 → 判 `result==1` →
   回写数据库；**逐条、失败即停、绝不重试**。

三层分工（谁负责什么，一眼能分清）
--------------------------------
    规划层 welove520.build_pages   只读 → 页面计划（含操作按钮的描述，纯 dict）
    操作层 本模块                     action → 预演 / 执行（无 Qt 依赖，CLI 与界面共用）
    渲染层 welove520.Dashboard     按钮 → 确认弹窗 → 后台线程跑 execute → 回显 + 热刷新

新增一个操作（例：以后做「工厂收菜」「火车发车」）
----------------------------------------------
    1. 在 `ACTIONS` 里加一条（id / group / title / params / desc）；
    2. 写 `_prepare_xxx(action, ctx) -> Preview`（选目标 + 前置校验 + 请求原文，不发包）；
       写 `_run_xxx(preview, ctx, sink) -> Outcome`（真发包 + 回写库）；
    3. 在 `_PREPARERS` / `_RUNNERS` 两个字典里按 id 登记。
    看板侧**一行都不用改** —— 操作台页按 `ACTIONS` + `ops_rows()` 自动渲染，
    新按钮自动出现、自动进确认弹窗、自动受益于热刷新（自检里有这条约束的点名检查）。

用法
----
    python lover_actions.py --list-actions              # 看看现在有哪些操作
    python lover_actions.py --preview harvest.ripe      # 只预演（不发包）
    python lover_actions.py --preview plant.all --item-id 201004
    python lover_actions.py --run harvest.ripe --send   # 真发（默认只预演，纪律同脚本）
    python lover_actions.py --run recover.apply --send  # 补账：把落盘响应回写库
    python lover_actions.py --selftest                  # 离线自检（临时库 + 假 sender，不发包）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import catalog  # noqa: E402  （作物配置表：产量 / 经验 / 生长时长 / 解锁等级）
import checkin_lover as checkin_mod  # noqa: E402  （小程序链路：每日想你 / 纪念日 / 爱情树）
import credentials  # noqa: E402  （access_token 只在本地文件/环境变量里）
import factory_lover as fl  # noqa: E402  （工厂：选厂 / 校验 / 回写 —— 单一实现）
import farm_signin as fsig  # noqa: E402  （农场每日签到：sig 链路，可离线签名）
import farm_giftbox as fgb  # noqa: E402  （农场宝箱：判据 + 只开免费箱，绝不花彩虹币）
import farm_ad_reward as far  # noqa: E402  （农场广告奖励：看 ad_leftcounts + 逐条领）
import farm_nest as fnest  # noqa: E402  （农场鸟巢：nestlist 查状态 + collect 收获）
import farm_market as fmkt  # noqa: E402  （农场市场：刷新点查货架 + 按名单买）
import farm_npc_order as fnpc  # noqa: E402  （农场小动物：全景 msg_type=16 订单池 + complete/refuse）  （农场市场：刷新点查货架 + 按名单买，带金币下限）
import farm_train as ftr  # noqa: E402  （农场火车：全景 msg_type=127 车厢状态 + 领奖/装箱/缺货排产）
import farm_panda as fpd  # noqa: E402  （熊猫侦探社：全景 msg_type=29 状态 + find/buy 挑数量最多那档）
import farm_secretshop as fss  # noqa: E402  （神秘商店：coupon_shop / crystal_shop + 按名单兑换）
import farm_terrain as fte  # noqa: E402  （果树 / 花丛：fruit/harvest、tree|flowerbush 的 clean / revive）
import farm_fishery as ffi  # noqa: E402  （鱼饵垂钓：fishery/fish + 鱼饵厂排产，全景 msg_type=104）
import feed_lover_animals as fa  # noqa: E402  （动物喂养：本地校验 / 回写 —— 单一实现）
import harvest_lover_crops as hv  # noqa: E402  （收获：选地 / 校验 / 回写 —— 单一实现）
import lover_freshness as frh  # noqa: E402  （数据新鲜度闸：过期数据不许自动发包）
import lover_pending as lpd  # noqa: E402  （写台账：发包前登记、超时后对账）
import order_lover as ol  # noqa: E402  （订单：提交 / 等完成 / 领奖 / 删除 —— 单一实现）
import plant_lover_crops as pl  # noqa: E402  （种植：同上）
import quantity as qty  # noqa: E402  （需求量 / 现有量 / 正在生产量的唯一口径）
import store_policy as sp  # noqa: E402  （仓库策略 / 订单规则 / 生产与出售计划）

OUT_DIR = hv.OUT_DIR                      # data/responses/：原始报文与落盘响应都在这里
HARVEST_SOURCE = hv.SOURCE_PREFIX         # "crops-harvest"
PLANT_SOURCE = pl.SOURCE_PREFIX           # "crops-plant"
FACTORY_HARVEST_SOURCE = fl.SOURCE_HARVEST   # "factory-harvest"
FACTORY_PRODUCE_SOURCE = fl.SOURCE_PRODUCE   # "factory-produce"
FACTORY_CANCEL_SOURCE = fl.SOURCE_CANCEL     # "factory-cancel"
FEED_SOURCE = fa.SOURCE_PREFIX               # "animals-feed"
ANIMAL_HARVEST_SOURCE = fa.SOURCE_PREFIX_HARVEST   # "animals-harvest"
ORDER_SOURCE = ol.SOURCE_PREFIX               # "order"（文件名 order-<kind>-<ts>-<order_id>）
RESP_NAME = re.compile(
    r"^(crops-(?:harvest|plant)|factory-(?:harvest|produce|cancel)"
    r"|animals-(?:feed|harvest)"
    r"|order-(?:query|accomplish|reward|refuse))"
    r"-(\d+)-(\d+)\.resp\.txt$")


class ActionError(Exception):
    """操作层的人话错误（界面直接拿去显示，不抛栈）。"""


# **只给自检/测试用的发包注入点**：非 None 时 `execute()` 用它代替真发包函数。
# 生产路径（CLI、看板按钮）永远是 None —— 走的就是 `harvest/plant` 脚本里的 `send_batch`。
# 有了它，「界面点击 → 预演 → 执行 → 回写 → 热刷新」这条链路才能在离线自检里被真正跑一遍
# （否则自检要么真发包，要么只能测到预演为止）。
SENDER_OVERRIDE = None


def _s(value: object, dash: str = "—") -> str:
    """值 → 显示串：None / 空串显示成破折号（界面上不留空白格子）。"""
    if value is None:
        return dash
    text = str(value).strip()
    return text if text else dash


# ============================================================================
# 一、操作注册表（界面上的按钮全部由它生成）
# ============================================================================
#
# 每条的字段：
#   id      动作标识（`<族>.<动作>`）—— 同时也是 `_PREPARERS` / `_RUNNERS` 的键
#   group   界面上归到哪一组（一键操作 / 逐块操作 / 补账）
#   title   按钮上的人话标题
#   desc    这个动作到底做什么（进确认弹窗与 `--list-actions`）
#   params  需要的参数名（界面按它决定要不要放作物下拉、地块从哪来）
#   write   True = 会产生真实写操作的网络请求（界面会给红色提示）

ACTIONS: tuple[dict, ...] = (
    {"id": "harvest.ripe", "group": "一键操作", "title": "收获全部成熟",
     "desc": "把当前快照里所有成熟地块（left_time<=0）按作物分组收掉 —— "
             "同一种作物合并成一条请求（服务端一条请求只吃一个 item_id）。",
     "params": (), "write": True},
    {"id": "harvest.item", "group": "逐块操作", "title": "收获这种作物的全部成熟地",
     "desc": "只收下拉里选中的那种作物的成熟地块。",
     "params": ("item_id",), "write": True},
    {"id": "harvest.field", "group": "逐块操作", "title": "收获这块",
     "desc": "只收指定的这一块地（地块行右侧的按钮）。",
     "params": ("field_ids",), "write": True},
    {"id": "plant.all", "group": "一键操作", "title": "全部空地种满",
     "desc": "把当前快照里所有空地种上下拉里选中的作物；金币不够 / 等级不够会被前置校验拦住。",
     "params": ("item_id",), "write": True},
    {"id": "plant.field", "group": "逐块操作", "title": "种这块",
     "desc": "把指定的这一块空地种上下拉里选中的作物（地块行右侧的按钮）。",
     "params": ("item_id", "field_ids"), "write": True},
    {"id": "factory.harvest", "group": "一键操作", "title": "工厂 · 收全部完工产品",
     "desc": "把所有工厂里已完工（left_time<=0）的产品收掉 —— 一个工厂一条请求"
             "（服务端一条请求只吃一个 factory_id），同厂的多个 product_ids 合并发。",
     "params": (), "write": True},
    {"id": "factory.harvest.one", "group": "工厂操作", "title": "收这个工厂的完工产品",
     "desc": "只收指定工厂的完工产品（工厂行右侧的按钮）。",
     "params": ("factory_id",), "write": True},
    {"id": "factory.produce", "group": "工厂操作", "title": "给工厂排产",
     "desc": "给指定工厂排上下拉里选中的产品；产品不属于这座工厂 / 队列已满 / "
             "原料不够 / 等级不够都会被前置校验拦住。",
     "params": ("factory_id", "item_id"), "write": True},
    {"id": "factory.cancel", "group": "工厂操作", "title": "取消这锅生产",
     "desc": "取消指定工厂的一锅在产产品（product 行右侧的按钮）：原料按配置表原数退还，"
             "进度作废、不给产物不给经验 —— 完工的锅不该取消，该去收获。",
     "params": ("factory_id", "product_id", "item_id"), "write": True},
    {"id": "animal.feed", "group": "一键操作", "title": "动物 · 喂养全部空闲动物",
     "desc": "把当前快照里所有「空闲（last_feed_time<0）」的动物喂上 —— "
             "按**物种**分成多条请求（服务端一条请求只吃一个 item_id，而 item_id 是动物产物），"
             "喂养要消耗对应饲料：品种-产物链不一致 / 饲料不够 / 动物在生产中或待收，"
             "都会被本地前置校验拦住，一条都不发。",
     "params": (), "write": True},
    {"id": "animal.feed.yard", "group": "动物操作", "title": "喂这座栏里的空闲动物",
     "desc": "只喂指定栏里可喂（空闲）的动物（栏行右侧的按钮）。",
     "params": ("yard_id",), "write": True},
    {"id": "animal.harvest", "group": "一键操作", "title": "动物 · 收取全部产物",
     "desc": "把当前快照里所有「有产物待收」的动物收一遍（animals/harvest）："
             "按**产物**分成多条请求（一条请求一个 item_id，yards_info 是裸动物 ID 数组）。"
             "还没到产出时间、已经收过的都不动；货仓放不下会被本地前置校验拦住 —— "
             "客户端遇到仓库满也不发请求。收完动物回到空闲，可以再喂。",
     "params": (), "write": True},
    {"id": "animal.harvest.yard", "group": "动物操作", "title": "收这座栏的产物",
     "desc": "只收指定栏里有产物的动物（栏行右侧的按钮）。",
     "params": ("yard_id",), "write": True},
    {"id": "animal.auto", "group": "一键操作", "title": "养殖 · 自动喂养一轮",
     "desc": "无人值守用的那一轮：① 饲料厂里有完工的饲料先收进仓库；"
             "② 把空闲动物**能喂几只喂几只**（现有饲料 + 本轮收进来的）；"
             "③ 剩下的缺口去饲料厂排产 —— **一锅 3 份**，所以缺 7 份排 3 锅、缺 1 份也排 1 锅，"
             "受饲料厂空位 / 谷仓原料 / 解锁等级三重限制，绝不硬发。",
     "params": (), "write": True},
    {"id": "order.run", "group": "一键操作", "title": "订单 · 只提交一单",
     "desc": "取最新订单 → 领掉已完成的 → **只提交一单**（库存够的里按每份货收益挑最优的一单）→ "
             "等几秒再取一次 → 领奖。不做删单与补货；要那两件事请用「自动跑一轮」。",
     "params": (), "write": True},
    {"id": "order.submit", "group": "订单操作", "title": "提交这单",
     "desc": "提交指定订单（order/accomplish）：服务端按订单需求扣掉仓库里的货，"
             "并给这个槽位塞一张新单。货不够 / 还在倒计时 / 已经提交过都会被本地拦住。",
     "params": ("order_id",), "write": True},
    {"id": "order.reward", "group": "订单操作", "title": "领取奖励",
     "desc": "领取指定订单的奖励（order/reward）：只有 status=1（已完成）的单能领，"
             "金币按响应 msg 103 的 gold_inc 入账，流水记一条。",
     "params": ("order_id",), "write": True},
    {"id": "order.refuse", "group": "订单操作", "title": "删除订单",
     "desc": "删除不想要的订单（order/refuse）：服务端会把这个槽位换成一张新单。"
             "**已完成待领奖的单不允许删**（该领奖，删了白干）。",
     "params": ("order_id",), "write": True},
    {"id": "order.refresh", "group": "订单操作", "title": "取最新订单",
     "desc": "发一次只读的 order/query，把订单实时板对齐到服务端当前状态"
             "（两次之间至少隔 3 秒，防「秒问」）。响应里的 msg 226 还会带来"
             "**当日已完成单数**与两个每日奖励档位的状态。",
     "params": (), "write": False},
    {"id": "order.box", "group": "订单操作", "title": "领订单板每日奖励",
     "desc": "领取订单板每日奖励（order/boxreward）：当日完成 10 单 / 20 单各一个宝箱。"
             "只领服务端标记成「可领取」（`getStatus=1`）的档位，`box_index` 就是档位；"
             "10 / 20 都够就一次发两条，一条失败就停。",
     "params": ("box_index",), "write": True},
    {"id": "order.auto", "group": "一键操作", "title": "订单 · 自动跑一轮",
     "desc": "一轮自动流程：取单 → 领奖 → 按规则删单（名单 / 零库存且不自动生产 / "
             "预计超过 n 小时）→ 缺货自动生产（遵守仓库上下限与自动生产开关）→ "
             "**只提交一单** → 等几秒再取一次领奖。每条请求之间带随机抖动。",
     "params": (), "write": True},
    {"id": "order.cleanup", "group": "自动规则", "title": "按规则删掉没救的单",
     "desc": "只按三条规则（名单 / 零库存且不自动生产 / 预计超过 n 小时）清理订单，"
             "不提交、不补货；待领奖的会先领掉。适合先把烂单清干净再手动安排。",
     "params": (), "write": True},
    {"id": "order.rule.save", "group": "自动规则", "title": "保存订单自动删除规则",
     "desc": "设置「预计生产超过 n 小时就删单」的 n；零库存规则的开关由固定策略控制。",
     "params": ("hours",), "write": False},
    {"id": "order.blacklist.add", "group": "自动规则", "title": "加入删单名单",
     "desc": "把选中的物品加入「见到就删单」名单：订单需求里只要含它，整单直接删除。",
     "params": ("item_id",), "write": False},
    {"id": "order.blacklist.remove", "group": "自动规则", "title": "移出删单名单",
     "desc": "把选中的物品移出删单名单。",
     "params": ("item_id",), "write": False},
    {"id": "warehouse.policy.save", "group": "库存策略", "title": "保存这件物品的库存策略",
     "desc": "设置单件物品的库存上限（出售看它）/ 是否参与订单自动生产 / 是否自动出售；"
             "自动补货不看这些，它按「能生产就生产、耗时最短优先」。",
     "params": ("item_id", "min_count", "max_count", "auto_produce", "auto_sell"),
     "write": False},
    {"id": "warehouse.policy.drop", "group": "库存策略", "title": "把这件物品移出监控",
     "desc": "删掉这件物品的策略行、并记进「已移出」名单：每页的清单默认列出**本段可生产的全部道具**"
             "（2026-10-29 起按「谁产」分段，不再全堆在谷仓页），移出是唯一需要用户表态的动作"
             "（之后它只出现在**本段**的「加回监控」下拉里）。"
             "移出后它不再参与自动出售；补货也按它的上下限走（没设就不补）。库存本身不受影响。",
     "params": ("item_id",), "write": False},
    {"id": "warehouse.seed", "group": "库存策略", "title": "铺默认物品清单",
     "desc": "按配置表把谷仓 / 货仓里的道具**一次性落成策略行**（0~0、自动开关关）："
             "清单里本来每一件都有一行可改，这个按钮只是省得逐个保存。",
     "params": (), "write": False},
    {"id": "warehouse.restock", "group": "一键操作", "title": "仓库 · 能生产就生产（补货）",
     "desc": "工厂有空位、原料够就排，按**耗时最短**优先（库存回补最快）；"
             "原料不够时补种对应作物。单轮任务数有上限；补到多少只看你设的数 ——"
             "**有上限补到上限、只设下限就补到下限、两样都没填就不补**"
             "（软顶只当天花板；上限与自动出售同一个上界，避免补了又卖）。"
             "**只排工厂 + 补种作物**：鸡蛋/牛奶/猪肉这类养殖产物不在这里补，"
             "归养殖通道（动物到点收一次才进仓库）。",
     "params": (), "write": True},
    {"id": "warehouse.sell", "group": "一键操作", "title": "仓库 · 按策略出售超上限",
     "desc": "把「高于上限且开了自动出售」的物品卖掉（market/sale），每次一条、带随机抖动。",
     "params": (), "write": True},
    {"id": "recover.apply", "group": "补账", "title": "补账：把落盘响应回写数据库",
     "desc": "扫 data/responses/ 里「发出去过、但还没入账」的收获 / 种植 / 工厂 / 动物响应，"
             "按响应回写数据库（幂等键去重，重复执行不会重复加账）。",
     "params": (), "write": False},
    # ---- 日常 · 小程序链路（mp / tree，无 sig；和农场的签名不是一套）----
    {"id": "checkin.daily", "group": "日常", "title": "每日想你 · 打卡（含刷新）",
     "desc": "小程序链路一条龙读取 + 打卡：my/info（昵称/在一起天数）→ "
             "daily/miss（想你了，一条写请求）→ daily/miss/record（本月 + 上月的逐日打卡）→ "
             "anni/list（纪念日）。今天已经打过就**一条都不发**（服务端 2205 也按「已打过」算）。",
     "params": (), "write": True},
    {"id": "checkin.refresh", "group": "日常", "title": "刷新打卡 / 纪念日 / 爱情树（只读）",
     "desc": "只发只读请求：my/info、daily/miss/record（本月 + 上月）、anni/list、"
             "tree/getInfo。**不打卡、不浇水、不领奖**；用来把页面上的月历和状态对齐到服务端。",
     "params": (), "write": False},
    {"id": "checkin.tree", "group": "日常", "title": "爱情树 · 一键日常",
     "desc": "登录奖励（可广告加倍）→ 浇水 / 晒太阳（树缺了才发）→ 随机爱心 → 容器爱心 → "
             "按服务端剩余次数施肥（最多 3 次，配置可改）。每件事单独成败，某一步失败不影响后面。",
     "params": (), "write": True},
    # ---- 日常 · 农场 sig 链路（`sweet.api` + MD5 签名；和上面的小程序链路并列，别混）----
    {"id": "farm.signin", "group": "日常", "title": "农场 · 每日签到",
     "desc": "农场每日签到（`/v1/game/farm/signin`）：一条 POST，走农场那套 "
             "`MD5(PREFIX + METHOD&path&参数 + SUFFIX)` 签名（`lover_sig.py`，本地可算，"
             "不需要 App / 模拟器）。响应 `msg_type=119` 就是全部状态：8 天双人签到记录、"
             "我的/对方连签、最长连签、补签卡 —— 没有第二条只读接口。"
             "签完落进 `checkin_state.json` 的 `farm_signin` 段，页面只读它。",
     "params": (), "write": True},
    {"id": "farm.giftbox", "group": "日常", "title": "农场 · 自动开宝箱（只免费）",
     "desc": "农场场景里那个木箱（`/v1/game/farm/giftbox/open`）。**有没有宝箱不在开箱接口里判**，"
             "而是看进农场那份 `/v1/game/farm/panorama` 的 `msg_type=2.gift_box`："
             "为空 = 场上没箱子；`cost_rainbow_coin=0` = 免费可开，>0 = 要花彩虹币。"
             "本动作**只开 0 币的**：一遇到收费箱就停、一条写请求都不发；"
             "开完再拉一次全景看下一个，最多 6 个。",
     "params": (), "write": True},
    {"id": "farm.ad", "group": "日常", "title": "农场 · 领广告奖励（随机奖励 / 体力）",
     "desc": "「看广告得奖励」那两个不需要选目标的（`/v1/game/farm/ad-video/view` 随机奖励、"
             "`/v1/game/farm/ad-video/obtain/accEnergy` 体力 +60）。"
             "**还能领几次**看进农场那份全景的 `msg_type=172.ad_leftcounts`，"
             "不用试错。本动作先只读拉一次次数，次数为 0 的那类一条都不发，"
             "逐条领到服务端回 `20150 广告数量不足` 为止。"
             "⚠ 实测服务端**不校验 play_id**（随手编的 6 位数照样发奖），"
             "所以这是「跳过广告直接领」，不是「自动播广告」。",
     "params": (), "write": True},
    {"id": "farm.nest", "group": "经营", "title": "农场 · 鸟巢自动收获",
     "desc": "农场里的鸟巢（`/v1/game/farm/gardennest/nestlist` 查、`gardennest/collect` 收）。"
             "每个巢 `status`：0=飞行中在攒、1=已满可收、2=空巢没放鸟；"
             "`currCount/limitCount` 是现成件数 / 满额件数，`flySpeed`+`flyStartTime` "
             "能算出下一件还要多久。本动作先只读拉一次 nestlist，"
             "把 `currCount>0` 的巢逐个 collect（**不等满**，有几件收几件），"
             "空巢和飞行中没产出的一个请求都不发。",
     "params": (), "write": True},
    {"id": "farm.market", "group": "经营", "title": "农场 · 市场（刷新后按名单自动买）",
     "desc": "农场市场（`/v1/game/farm/market/query` 查、`market/buy` 买）。"
             "**刷新时间由服务端给**（`next_refresh_time`，实测 23:00 整），所以不猜周期："
             "到这个时刻之后才去拉最新货架。买什么看本号的 `market_watch.json` 名单："
             "只在售、且 `item_id` 在名单里、且买完金币余额不低于 `min_gold_keep` 的格子"
             "才会下单（预算按「余额 − 已花」逐个扣，名单顺序 = 优先级）。"
             "⚠ `buy` 的参数 `id` 是**货架槽位号**（抓包里是 4），不是 item_id；"
             "`coin` 是那一格的**总价**（3 件大豆 = 9 币，不是单价）。"
             "读不到金币余额时一格都不买 —— 不拿过期余额花钱。",
     "params": (), "write": True},
    {"id": "farm.market.keep", "group": "经营", "title": "市场名单 · 设置金币下限",
     "desc": "只写本地 `market_watch.json`（不发包）：买完后金币余额低于这个数就不买；"
             "0 = 不限。界面上的输入框改完自动保存，不用点确认。",
     "params": ("min_gold_keep",), "write": False},
    {"id": "farm.market.watch", "group": "经营", "title": "市场名单 · 加入 / 移出物品",
     "desc": "只写本地 `market_watch.json`（不发包）。加入时排在名单末尾，"
             "**名单顺序就是优先级**（钱不够全买时先买排在前面的）。",
     "params": ("item_id", "op"), "write": False},
    {"id": "farm.npc", "group": "经营", "title": "农场 · 小动物找物品（按名单完成 / 取消）",
     "desc": "小动物订单（`npc/order/complete` 完成、`npc/order/refuse` 取消）。"
             "订单池**不额外发查询**：就在 `panorama` 的 `messages[2]`（`msg_type=16.orders`），"
             "同一份全景的 `msg_type=3` 还给出仓库库存。"
             "⚠ `appear_left_time` 是**还有多久到场**（客户端 `NPCManager.tick()` 到点才 "
             "`initNPC`）：`>0` 时 complete / refuse 都回 `20095`，所以只动已到场的单。"
             "名单里的单：仓库够就完成（`rainbow_coin` 恒为 0，缺货在本地拦下，"
             "绝不花彩虹币补齐）；不在名单的单：取消腾槽。"
             "完成 / 取消后服务端立刻补一单到同槽位，一轮只处理开局快照。",
     "params": (), "write": True},
    {"id": "farm.npc.watch", "group": "经营", "title": "小动物订单名单 · 加入 / 移出物品",
     "desc": "只写本地 `npc_order_watch.json`（不发包）。名单里的完成、名单外的取消；"
             "`mode=all`（默认）要求订单所需物品**全部**在名单里。",
     "params": ("item_id", "op"), "write": False},
    {"id": "farm.train", "group": "经营", "title": "农场 · 火车（领奖 / 装箱 / 缺货排产）",
     "desc": "农场火车（`train/collect` 领奖、`train/containerize` 装箱）。"
             "状态**不额外发查询**：就在 `panorama` 的 `messages[23]`（`msg_type=127`），"
             "同一份全景的 `msg_type=3` 给出仓库库存。"
             "车厢状态：0 = 未装箱、1 = 已装箱、2 = 可领奖（客户端 `TRAIN_BOX_STATUS` 同值）。"
             "一轮四件事：① `box_status=2` 的车厢按列车一条 `collect`（`slots` 格式 "
             "`<列车>:<车厢>`，多节逗号拼接）领奖；② `train_status=0` 且 `box_status=0` "
             "且库存够的车厢 `containerize` 装箱（`rainbow_coin` 恒 0，缺货本地拦下）；"
             "③ 领过奖的列车本轮不再装箱（服务端已换新需求）；"
             "④ 车厢缺什么就排产 —— **这一轮的上限临时取车厢需求量**，"
             "不受「物品上限」封顶（单节要 6 件而上限填 2 也照样排到 6）。",
     "params": (), "write": True},
    {"id": "farm.train.watch", "group": "经营", "title": "火车装箱名单 · 加入 / 移出物品",
     "desc": "只写本地 `train_watch.json`（不发包）。⚠ 与市场 / 小动物相反："
             "**空名单 = 车厢要什么装什么**；填了名单就只装名单里的（保护稀有货）。",
     "params": ("item_id", "op"), "write": False},
    {"id": "farm.train.load", "group": "经营", "title": "火车 · 装这一节车厢",
     "desc": "`train/containerize` 单节装箱：`containerized_farm_id` / `slot` / "
             "`train_item_id` / `rainbow_coin=0`。四道闸：列车已解锁、`train_status=0`"
             "（未装满）、`box_status=0`（未装箱）、库存够这一节 —— 缺货本地拦下"
             "（服务端会回 20121「物品不足」），**绝不花彩虹币补**。一条写请求，不重试。",
     "params": ("train_item_id", "slot"), "write": True},
    {"id": "farm.train.collect", "group": "经营", "title": "火车 · 领这一节车厢的奖励",
     "desc": "`train/collect`：`slots=<列车>:<车厢>`（客户端 `sendCollectPrizeRequest` 同款格式）。"
             "只领 `box_status=2`（可领奖）的那一节，一条写请求；"
             "领完服务端立刻把这一节换成新需求（回执 `msg_type=127` 就是那份新状态）。",
     "params": ("train_item_id", "slot"), "write": True},
    {"id": "farm.panda", "group": "经营", "title": "熊猫侦探社 · 寻找 + 买数量最多那档",
     "desc": "熊猫侦探社（`panda/find` 找物、`panda/buy` 买下某一档）。"
             "状态**不额外发查询**：就在 `panorama` 的 `messages[3]`（`msg_type=29`），"
             "一次给全 `hire_count` / `hire_left_time` / `sleep_left_time` / "
             "`findItemLeftTime` / `panda_card_left_count`。"
             "判据：`hire_left_time>0` 或 `panda_card_left_count>0` = 已雇佣；"
             "`sleep_left_time>0` = 睡觉中（买完 / 放弃后要睡 2 小时，`find` 会回 20047）；"
             "`findItemLeftTime` 是**结果过期时刻**（绝对 ms，3 小时），`-2` = 没有待买结果。"
             "一轮：有结果就买；没结果就按名单目标 `find`，再买**数量最多**那一档"
             "（服务端给 x2/x4/x6 多档，各带 `id`，`buy` 的参数是那个 `id`，不是 item_id）。"
             "买之前用 `max_coin`（0=不限）与金币余额挡一遍，挡完一个不剩就一条都不发。"
             "**绝不自动雇佣**（花彩虹币）。",
     "params": (), "write": True},
    {"id": "farm.panda.watch", "group": "经营", "title": "熊猫寻找名单 · 选目标 / 加入 / 移出",
     "desc": "只写本地 `panda_watch.json`（不发包）。`target` = 设为这一轮要找的物品，"
             "`add` = 加入名单，`remove` = 移出。⚠ 与火车相反：**空名单 = 什么都不找** —— "
             "找物是要花钱的事（买一档几十金币），必须有明确目标才动。",
     "params": ("item_id", "op"), "write": False},
    {"id": "farm.panda.hire", "group": "经营", "title": "熊猫侦探社 · 手动雇佣（花彩虹币）",
     "desc": "**手动**雇佣，花彩虹币：`hire_id=1` 15 币 / 1 天，`2` 60 币 / 5 天，"
             "`3` 100 币 / 10 天（客户端 `RedPandaHelpView`；活动期 ×0.8）。"
             "自动化里**一次都不会调用这个动作** —— 花钱的事必须人点头。",
     "params": ("hire_id",), "write": True},
    {"id": "farm.secretshop", "group": "经营", "title": "神秘商店 · 按名单 + 保底自动兑换",
     "desc": "神秘商店（`secretshop` 查内容、`secretshop/buy` 兑换），**每天 20:00 刷新**。"
             "一轮：拉一次只读商店（`coupon_shop` 彩券商店 + `crystal_shop` 水晶商店）→ "
             "读本地库存 → 按 `secretshop_watch.json` 判定 → 逐条兑换。\n"
             "判定顺序：`buy_count_left=0`（已兑完）跳过 → 是不是扭蛋券（200005，独立开关 + "
             "彩券/水晶保底）→ 在不在名单 → 够不够钱（按本轮已花逐笔扣）→ 单轮上限。\n"
             "⚠ `buy` 的 `type` 是**商店号**（1=彩券 / 2=水晶），`item_id` 是**要买的东西**；"
             "`rainbow_coin` 恒 0（绝不用彩虹币补差价）。真失败就停，不硬打后面的。",
     "params": (), "write": True},
    {"id": "farm.secretshop.query", "group": "经营", "title": "神秘商店 · 只刷新（不兑换）",
     "desc": "只发一条只读 `secretshop`，把两个商店的当前商品与 `buy_count_left` 落进 "
             "`checkin_state.json` 的 `farm_secretshop` 段；**一条兑换都不发**。",
     "params": (), "write": False},
    {"id": "farm.secretshop.buy", "group": "经营", "title": "神秘商店 · 兑换单件",
     "desc": "手动兑换一件：`type=商店号` + `item_id=要买的东西` + `rainbow_coin=0`。"
             "本地先挡三道：`buy_count_left=0` 不换、货币不够不换、"
             "不在商店列表里不换 —— 挡下来就一条都不发。",
     "params": ("shop", "item_id"), "write": True},
    {"id": "farm.secretshop.watch", "group": "经营", "title": "神秘商店 · 自动兑换名单",
     "desc": "只写本地 `secretshop_watch.json`（不发包）：`op=add` 加入、`op=remove` 移出。"
             "名单里的东西**够钱就换**（不看保底）；扭蛋券不看名单，只看它自己的开关与保底。",
     "params": ("item_id", "op"), "write": False},
    {"id": "farm.secretshop.floors", "group": "经营", "title": "神秘商店 · 扭蛋券开关与保底",
     "desc": "只写本地 `secretshop_watch.json`（不发包）：`gacha` 开/关扭蛋券自动兑换，"
             "`coupon_floor` / `crystal_floor` = 换完**每种颜色**至少留多少。"
             "低于保底就不换扭蛋券 —— 这样不会一小时把彩券清空。",
     "params": ("gacha", "coupon_floor", "crystal_floor"), "write": False},
    {"id": "farm.orchard.harvest", "group": "农场", "title": "果园花圃 · 收获选中的果树",
     "desc": "果树收果：`fruit/harvest`，body `{tree_id, item_id}` —— ⚠ 这里的 `item_id` 是"
             "**产物**的 id（苹果树 106001 → 苹果 205001），不是树的 item_id"
             "（客户端 `TreeManager.APIHarvest` 就是这么调的）。"
             "`left_time<=0` 或 `produce_start_time + 配置时长` 已到点才算熟，没熟一条都不发。"
             "⚠ **花丛没有收获**：花蜜是蜜蜂搬进蜂箱的，收蜂蜜在蜂箱（`beehive/harvest`）。",
     "params": ("point",), "write": True},
    {"id": "farm.orchard.harvest_all", "group": "农场", "title": "果园花圃 · 收获全部已成熟",
     "desc": "把所有已成熟的果树各收一次：**一棵一条请求**（`fruit/harvest` 只吃一个 tree_id），"
             "逐条发、第一次失败就停，不并行不重试。最多 10 棵一轮。"
             "每收一次 `collect_count+1`，收满配置 `count` 次这棵树就枯萎（要复活或砍）。",
     "params": (), "write": True},
    {"id": "farm.orchard.revive", "group": "农场", "title": "果园花圃 · 复活选中的果树/花丛",
     "desc": "`tree/revive` / `flowerbush/revive`，body 带 `revive_farm_id`（自己的 farm_id，"
             "取自快照）+ `id`。只有「枯萎且还有复活机会」的才发："
             "`revive_count>=1 && status==CONFIRM` 的枯树、`status==RECEIVE` 的枯树都只能砍。"
             "复活会消耗一次性的复活机会。",
     "params": ("point",), "write": True},
    {"id": "farm.orchard.request", "group": "农场", "title": "果园花圃 · 请好友复活",
     "desc": "`tree/requestRevive` / `flowerbush/requestRevive`，body 只有 `{id}`。"
             "枯萎且**没请过**（`revive_status != REQUEST`）才发；不消耗自己的复活机会，"
             "好友农场里会出现「可复活」标记。",
     "params": ("point",), "write": True},
    {"id": "farm.orchard.clean", "group": "农场", "title": "果园花圃 · 砍伐（不可逆）",
     "desc": "`tree/clean` / `flowerbush/clean`，body `{id, item_id, rainbow_coin:0, "
             "clean_tree_new:1, cost_item_id:<工具>}`。工具优先级逐字照客户端 `tryCut`："
             "绑定园艺刀 901007 万能（有货先用）→ 配置 `material.id`（苹果树 901003 木锯 / "
             "花丛 901001 铁铲）→ 它的绑定版 `id+3`。一件都没有就**一条都不发**。"
             "⚠ **不可逆**：砍掉后要重新种，所以只有这一个红色手动按钮，自动化永不调用。",
     "params": ("point",), "write": True},
    {"id": "farm.hive.harvest", "group": "农场", "title": "蜂箱 · 收蜂糖（选中的蜂箱）",
     "desc": "`beehive/harvest`，body `{beehive_id, item_id:211001}`"
             "（2026-10-29 抓包逐字，见 `docs/接口与签名.md` §90）。"
             "`collect_count` 是**箱内存蜜**，= 0 就是空箱、**一条都不发**。"
             "蜂糖不是种的：蜜蜂把花丛的花蜜搬进蜂箱攒出来，所以「缺蜂糖 → 去补种」是错的。",
     "params": ("point",), "write": True},
    {"id": "farm.hive.harvest_all", "group": "农场", "title": "蜂箱 · 收全部可收的蜂糖",
     "desc": "把所有**箱里有蜜**的蜂箱各收一次：一只一条 `beehive/harvest`，逐条发、"
             "第一次失败就停，不并行不重试。手动口径是「有蜜就收」；"
             "自动化走 `farm.hive.auto`，**等满箱**才收（不把 16 小时一份的产出拆碎）。",
     "params": (), "write": True},
    {"id": "farm.hive.auto", "group": "农场", "title": "蜂箱 · 自动收蜂糖（满箱才收）",
     "desc": "自动化通道 `hive` 走这个动作：只收 `collect_count >= HIVE_AUTO_MIN_HONEY`"
             "（满箱 100）的蜂箱；箱里**没有蜜蜂**时只要还有蜜就收"
             "（没蜜蜂不会再往里搬，等满箱是永远等不到的）。"
             "蜂箱没有 `produce_start_time`，所以这条通道靠「箱内蜜量」判，不排到期时刻。",
     "params": (), "write": True},
    {"id": "farm.fishery.fish", "group": "农场", "title": "鱼饵垂钓 · 钓一次",
     "desc": "`fishery/fish`，body `{fishery_id, seafood_id, rainbow_coin:undefined}`"
             "（2026-10-29 抓包逐字，见 `docs/接口与签名.md` §93）。"
             "`fishery_id` = 熊猫垂钓大师（105026）的实例 id；`seafood_id` 是**要钓的海鲜**"
             "（207001 鱼肉 / 207002 龙虾 / 207003 小鸭羽毛），不是诱饵。"
             "一次耗 1 份对应诱饵、10 秒后完工，用 `factory/harvest` 收。"
             "本地拦：周期没到（`left_time>0`）/ 本周期已钓 2 次 / 渔场槽位被占 / 诱饵不足。",
     "params": ("seafood_id",), "write": True},
    {"id": "farm.fishery.harvest",
     "group": "农场", "title": "鱼饵垂钓 · 收获已完工",
     "desc": "`factory/harvest`，**每座厂一条**：熊猫垂钓大师（105026）里已完工的海鲜 + "
             "鱼饵工厂（105027）里已完工的诱饵；body "
             "`{factory_id, product_ids（这一锅合并发）, rainbow_coin:0, "
             "rainbow_discount_item:undefined}`（2026-10-31 抓包逐字）。"
             "只收 `factory.ready` 里的产物（在产的点不动，收也收不了）；"
             "两处都没完工 → 本地一条都不发。收成品是**纯收益**（不花原料、不占槽位之外的成本），"
             "而且渔场只有 1 个槽位 —— 不收走就钓不了下一条。",
     "params": (), "write": True},
    {"id": "farm.fishery.auto", "group": "农场", "title": "鱼饵垂钓 · 自动一轮",
     "desc": "自动化通道 `fishery` 走这个动作，一轮固定顺序："
             "① 收渔场里已完工的产物（腾出唯一槽位）→ ② 垂钓（最多 2 次/周期）→ "
             "③ 每次钓完等 10 秒（产物时长）再收 → ④ 诱饵低于下限就在鱼饵厂排产。"
             "判据全部来自服务端：`left_time=-1` 才钓、`fish_count` 记本周期次数、"
             "下一周期 = `op_time + left_time`（本地可算，不轮询）。",
     "params": (), "write": True},
)

ACTIONS_BY_ID = {entry["id"]: entry for entry in ACTIONS}

# 参数名 → 界面上的输入控件（渲染层按这个画；没有登记的参数当字符串处理）
PARAM_INPUTS = {
    "item_id": {"label": "作物", "kind": "select", "source": "crops"},
    "field_ids": {"label": "地块", "kind": "hidden"},
    "factory_id": {"label": "工厂", "kind": "hidden"},
    "product_id": {"label": "产品", "kind": "hidden"},
    "yard_id": {"label": "动物栏", "kind": "hidden"},
    "animal_ids": {"label": "动物", "kind": "hidden"},
    "order_id": {"label": "订单", "kind": "hidden"},
    "min_count": {"label": "下限", "kind": "spin", "minimum": 0, "maximum": 999, "step": 1},
    "max_count": {"label": "上限", "kind": "spin", "minimum": 0, "maximum": 999, "step": 1},
    "auto_produce": {"label": "自动生产（订单用）", "kind": "select",
                     "options": [{"value": "0", "label": "关"},
                                 {"value": "1", "label": "开"}]},
    "auto_sell": {"label": "自动出售", "kind": "select",
                  "options": [{"value": "0", "label": "关"},
                              {"value": "1", "label": "开"}]},
    "hours": {"label": "超过(小时)", "kind": "spin", "minimum": 0.5, "maximum": 24.0,
              "step": 0.5, "decimals": 1},
    "name": {"label": "名称", "kind": "hidden"},
}


def action_spec(action_id: str) -> dict:
    spec = ACTIONS_BY_ID.get(str(action_id))
    if spec is None:
        raise ActionError(f"不认识的操作：{action_id!r}（现有：{'、'.join(ACTIONS_BY_ID)}）")
    return spec


def action_title(action: dict) -> str:
    """`收获指定地块 ｜ 地块 9459974763` 这种「动作 + 对象」的人话标题。"""
    spec = ACTIONS_BY_ID.get(str(action.get("id")), {})
    params = dict(action.get("params") or {})
    bits = [str(spec.get("title") or action.get("id"))]
    if params.get("item_id"):
        action_id = str(action.get("id", ""))
        if action_id.startswith("factory."):
            bits.append(f"产品 {fl.product_label(params['item_id'])}")
        elif action_id.startswith(("warehouse.", "order.blacklist")):
            bits.append(str(sp.label_of(params["item_id"])))
        else:
            bits.append(f"作物 {pl.field_label(params['item_id'])}")
    ids = [str(x) for x in (params.get("field_ids") or ())]
    if ids:
        bits.append(("地块 " + "、".join(ids)) if len(ids) <= 3 else f"{len(ids)} 块地")
    if params.get("factory_id"):
        bits.append(f"工厂 {params['factory_id']}")
    if params.get("product_id"):
        bits.append(f"product {params['product_id']}")
    if params.get("yard_id"):
        bits.append(f"栏 {params['yard_id']}")
    animal_ids = [str(x) for x in (params.get("animal_ids") or ())]
    if animal_ids:
        bits.append(("动物 " + "、".join(animal_ids)) if len(animal_ids) <= 3
                    else f"{len(animal_ids)} 只动物")
    if params.get("order_id"):
        bits.append(f"订单 {params['order_id']}")
    return " ｜ ".join(bits)


# ============================================================================
# 二、上下文：一份「现在的地」的只读快照（读库，毫秒级，不发包）
# ============================================================================

@dataclass
class Context:
    """操作层的输入：库连接 + 当前快照的地块行 + 报文时刻。"""

    store: object
    rows: list[dict]
    base_ms: int
    origin: str
    db_path: Path
    token: str | None = None
    fv: str | None = None
    timeout: float = hv.DEFAULT_TIMEOUT
    use_proxy: bool = False
    _own_store: bool = False

    def close(self) -> None:
        if self._own_store and self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001 —— 关连接失败不该影响结果回显
                pass

    # ---- 派生信息（界面与预演都用）----
    @property
    def level(self) -> int | None:
        return pl.level_of(self.store)

    @property
    def wallet(self) -> int | None:
        return pl.wallet_of(self.store)


def load_context(db_path: Path | str = None, *, store=None, refresh: bool = False,
                 token: str | None = None, fv: str | None = None,
                 timeout: float = hv.DEFAULT_TIMEOUT, use_proxy: bool = False,
                 db_enabled: bool = True) -> Context:
    """取操作层要用的上下文：默认**读库里的当前快照**，`refresh=True` 时先发一次 panorama。

    只读接口（panorama）与写操作的纪律分开：刷新失败就中止，绝不带着旧数据去写。
    """
    import lover_db

    path = Path(db_path) if db_path is not None else Path(lover_db.DEFAULT_DB)
    own = False
    if store is None and db_enabled:
        store = hv.open_store(path)
        own = True
    rows, base_ms, origin = hv.current_fields(store, refresh=refresh, token=token, fv=fv,
                                             timeout=timeout, use_proxy=use_proxy)
    return Context(store=store, rows=rows, base_ms=base_ms, origin=origin, db_path=path,
                   token=token, fv=fv, timeout=timeout, use_proxy=use_proxy, _own_store=own)


def refill(ctx: Context, *, refresh: bool = False) -> Context:
    """重读一遍地块行（同一个库连接，毫秒级、不发包），原地更新 `ctx`。

    界面每点一次按钮、每次数据变动后的重规划都先走这一步 ——
    免得拿着几分钟前的前端快照去写服务端。
    """
    rows, base_ms, origin = hv.current_fields(ctx.store, refresh=refresh, token=ctx.token,
                                             fv=ctx.fv, timeout=ctx.timeout,
                                             use_proxy=ctx.use_proxy)
    ctx.rows, ctx.base_ms, ctx.origin = rows, base_ms, origin
    return ctx


# ============================================================================
# 三、只读盘点：能收哪些地、能种哪些地、能种什么（界面靠这些画按钮）
# ============================================================================

def ripe_rows(ctx: Context, *, include_due: bool = False) -> list[dict]:
    """当前快照里**可收获**的地块行（与看板「农田」页同一口径：hv.maturity）。"""
    now = int(time.time() * 1000)
    out = []
    for row in ctx.rows:
        ok, _why = hv.maturity(row, ctx.base_ms, now, include_due)
        if ok:
            out.append(row)
    return out


def empty_rows(ctx: Context) -> list[dict]:
    """当前快照里**可种植**的空地行（`plant_item_id<=0` 且坐标齐全）。"""
    return [row for row in ctx.rows
            if pl.is_empty(row) and pl.num(row.get("x")) is not None
            and pl.num(row.get("y")) is not None]


def crop_options(ctx: Context | None = None, *, store=None, limit: int = 0) -> list[dict]:
    """可种作物下拉的选项（**全部**可种作物；未解锁 / 买不起在标签里标出来）。

    为什么列全部而不是只列「当前能种的」：界面是调试台 —— 让人看见「为什么不能种」
    比直接藏起来有用；真正拦下来的是 `precheck()`（它才是唯一有权拒绝的地方）。
    """
    cat = catalog.get_catalog()
    level = ctx.level if ctx is not None else (pl.level_of(store) if store else None)
    wallet = ctx.wallet if ctx is not None else (pl.wallet_of(store) if store else None)
    out: list[dict] = []
    for item_id, entry in cat.products.items():
        raw = entry.get("raw_config") or {}
        cost, grow = pl.num(raw.get("plant_cost")), pl.num(raw.get("time_produce"))
        if cost is None or grow is None:
            continue                       # 不是可种作物（没种子价 / 没生长时长）
        unlock = pl.num(raw.get("level_unlock"))
        locked = level is not None and unlock is not None and unlock > level
        poor = wallet is not None and wallet < cost
        # time_produce 的单位是**秒**（配置表口径），human_ms 吃的是毫秒 —— 别把 30 分钟写成 1 秒
        label = (f"{cat.name(item_id) or item_id} #{item_id} · {cost}金币/块 · "
                 f"生长 {pl.human_ms(int(grow) * 1000)}")
        if locked:
            label += f"  ※未解锁(Lv{unlock})"
        if poor:
            label += "  ※金币不足"
        out.append({"value": str(item_id), "label": label, "item_id": int(item_id),
                    "plant_cost": int(cost), "time_produce": int(grow), "level_unlock": unlock,
                    "locked": locked, "affordable": not poor})
    out.sort(key=lambda x: (x["level_unlock"] if x["level_unlock"] is not None else 0,
                            x["time_produce"], x["item_id"]))
    return out[:limit] if limit else out


def default_crop(ctx: Context) -> str:
    """下拉的默认选中项：优先「上次种的」（`plant_log`），否则最短生长期的可种作物。"""
    last = pl.last_planted_item(ctx.store)
    if last is not None:
        return str(last)
    options = [o for o in crop_options(ctx) if o["affordable"] and not o["locked"]]
    return (options[0]["value"] if options else (crop_options(ctx)[0]["value"]
                                                if crop_options(ctx) else ""))


# ---- 工厂（读同一份库快照，毫秒级、不发包）----

def factory_rows(ctx: Context) -> list:
    """当前快照的全部工厂（`fl.Factory`：本体行 + 在产产品 + 完工/空位派生）。"""
    return fl.load_factories(ctx.store) if ctx.store is not None else []


def _factory_cards(factories, ctx: Context, *, max_rows: int = 40,
                   key_prefix: str = "factory") -> list[dict]:
    """工厂卡片行（**一座厂一张卡，卡里每个队列一小行**）。

    工厂页与养殖页的「饲料厂」共用这一份实现 —— 两边只是选的工厂不同：
    工厂页 = 除饲料厂之外的全部工厂，养殖页 = 只取饲料厂（2026-10-19 用户要求
    「饲料厂转移到养殖栏」）。`key_prefix` 只为让两块的行 key 不撞。

    2026-10-31 用户再改口径：「工厂（一座一张卡片）、工厂产品明细、工厂全字段都删除；
    逐厂操作的卡片做成多行 —— 工厂信息一行，生产队列每个槽位渲染成内置小方块，
    显示生产状态、物品（204012 奶酪）、(product 实例 id)；点空白槽位添加生产物品，
    点正在生产的槽位取消生产」。所以现在一座厂 = 多行同卡：

    * 首行「工厂信息」：队列占用 / 空位 + 收完工按钮（完工的锅合并一次收）；
    * 每个在产/完工槽位一行：状态 ｜ 物品（id）｜ product 实例 ｜ 剩余时间；
      生产中的行有「取消」（一锅一条请求，只退原料）；
    * 每个空槽位一行：自带产品下拉 + 「开始生产」按钮（对应「点空白槽位加物品」）。
    """
    out: list[dict] = []
    level = ctx.level
    for factory in list(factories or [])[:max_rows]:
        key = str(factory.id)
        used, cap = len(factory.products), factory.capacity or 0
        tone, tag_text = (("ok", "可收") if factory.ready
                          else ("warn", "在产") if factory.growing
                          else ("idle", "空闲"))
        if factory.building:
            tone, tag_text = "warn", "建造中"
        card = {"key": key, "title": f"{factory.name} #{key}",
                "sub": f"队列 {used}/{cap or '—'}"
                       + (f" ｜ 空位 {factory.free_slots}" if factory.free_slots else ""),
                "tag": {"text": tag_text, "tone": tone}}
        # ---- 首行：工厂信息 + 收完工 ----
        # `factory.name` 本身就带配置表 id（`105003 糕点铺`），别再重复一遍
        info_bits = [f"队列 {used}/{cap or '—'}"]
        if factory.free_slots:
            info_bits.append(f"空 {factory.free_slots} 个可排产")
        if factory.building:
            info_bits.append("建造中（排产会被拒 20083）")
        info_buttons = []
        if factory.ready:
            info_buttons.append(_btn(
                f"收完工产品（{len(factory.ready)} 锅）", "factory.harvest.one",
                {"factory_id": key}, tone="primary",
                tip="只收这座工厂；product_ids 逗号合并进一条请求"
                    + ("；下面每口完工的锅也标了 ✔" if len(factory.ready) > 1 else "")))
        out.append({"key": f"{key_prefix}-card-{key}-info", "tone": tone,
                    "caption": "工厂信息",
                    "hint": " ｜ ".join(info_bits),
                    "card": card, "inputs": [], "buttons": info_buttons})
        # ---- 队列槽位：一行一槽（在产/完工/空闲都画出来，空槽能直接排产）----
        now_ms = int(time.time() * 1000)
        options = (factory_options(factory, ctx, level=level)
                   if factory.free_slots and fl.factory_products(factory.item_id) else [])
        default = next((o["value"] for o in options if o["affordable"]),
                       options[0]["value"] if options else "")
        for index, product in enumerate(factory.products, start=1):
            pid = str(product.get("product_id"))
            item = int(product.get("item_id") or 0)
            name = fl.product_label(item)
            left = fl.product_left_ms(product, now_ms=now_ms)
            ready = fl.is_ready_product(product, now_ms=now_ms)
            if ready:
                caption, hint, buttons = (
                    f"队列 {index} ｜ ✔ 可收 ｜ {name}（{item}）",
                    f"product {pid} ｜ 已完工，点上面「收完工产品」一起收", [])
            else:
                due = now_ms + (left or 0)
                cfg = fl.product_config(item)
                refund = "、".join(f"{fl.product_label(m['id'])}×{m['count']}"
                                   for m in cfg["material"]) or "—"
                caption = f"队列 {index} ｜ 生产中 ｜ {name}（{item}）"
                hint = (f"product {pid} ｜ 剩 {fl.human_ms(left)}"
                        f"（{time.strftime('%m-%d %H:%M', time.localtime(due / 1000))} 完工）"
                        f" ｜ 取消退原料 {refund}，进度作废")
                buttons = [_btn(
                    "取消", "factory.cancel",
                    {"factory_id": key, "product_id": pid, "item_id": str(item)},
                    tone="danger",
                    tip=f"product {pid}（剩 {fl.human_ms(left)}）｜ 取消退原料 {refund}，"
                        "不给产物不给经验")]
            out.append({"key": f"{key_prefix}-card-{key}-slot-{pid}", "tone": tone,
                        "caption": caption, "hint": hint,
                        "card": card, "inputs": [], "buttons": buttons})
        for slot in range(used + 1, used + factory.free_slots + 1):
            # 2026-10-31 用户口径：**不显示功能解释**（「选产品后点「开始生产」…」那句
            # 常显 hint 删掉）—— 用法说明只留在按钮悬停 tip 里，不占版面。
            out.append({
                "key": f"{key_prefix}-card-{key}-empty-{slot}", "tone": tone,
                "caption": f"队列 {slot} ｜ 空闲",
                "hint": "",
                "card": card,
                "inputs": [{"id": "item_id", "label": "产品", "kind": "select",
                            "options": options, "value": default}] if options else [],
                "buttons": [_btn("开始生产", "factory.produce", {"factory_id": key},
                                 tone="plain", enabled=bool(options),
                                 tip="一条请求排一个产品；饲料一次一锅 3 份，一份喂一只动物")]
                if options else [],
            })
    return out


def animal_rows(ctx: Context) -> tuple[list[dict], list[dict]]:
    """当前快照的（栏行, 动物行）—— 与脚本同一口径（`fa.animal_rows`）。"""
    if ctx.store is None:
        return [], []
    return fa.animal_rows(ctx.store)


def feedable_rows(ctx: Context) -> list[dict]:
    """当前快照里**可喂**的动物（`idle`：从未喂过 = `last_feed_time<0` 且没有待收产物）。"""
    _yards, animals = animal_rows(ctx)
    return [animal for animal in animals if fa.animal_state(animal) == fa.ST_IDLE]


def factory_options(factory, ctx: Context, *, level: int | None = None) -> list[dict]:
    """一座工厂可排产产品的下拉选项（全部能产的；缺料/未解锁在标签里标出来）。

    2026-10-31 用户口径：**标签只留产品名**（超长的「· 原料 … · 05分钟 ·」把下拉
    撑爆、一行被挤成两行）—— 原料 / 耗时挪进每项的悬停提示 `tip`（渲染层用
    `setItemData(ToolTipRole)` 挂上），缺料 / 未解锁只留一个 `※` 标记。
    """
    out: list[dict] = []
    for item_id in fl.factory_products(factory.item_id):
        cfg = fl.product_config(item_id)
        mats = "、".join(f"{fl.product_label(m['id'])}×{m['count']}" for m in cfg["material"])
        missing = []
        for m in cfg["material"]:
            have = fl.warehouse_count(ctx.store, m["id"], category=1)
            if have is not None and have < int(m["count"]):
                missing.append(f"{fl.product_label(m['id'])} 缺")
        unlock = cfg.get("level_unlock")
        locked = level is not None and unlock is not None and unlock > level
        label = cfg["name"] or str(item_id)
        if missing:
            label += "  ※缺料"
        if locked:
            label += f"  ※未解锁(Lv{unlock})"
        tip = f"原料 {mats or '—'} ｜ 耗时 {fl.human_ms((cfg['time_produce'] or 0) * 1000)}"
        if missing:
            tip += f" ｜ {'、'.join(missing)}"
        if locked:
            tip += f" ｜ Lv{unlock} 解锁"
        out.append({"value": str(item_id), "label": label, "item_id": int(item_id),
                    "tip": tip, "locked": locked,
                    "affordable": not missing and not locked})
    return out


# ============================================================================
# 四、操作行（界面上的「一行 = 说明 + 输入 + 按钮」；纯 dict）
# ============================================================================

def _btn(label: str, action_id: str, params: dict, *, tone: str = "", tip: str = "",
         enabled: bool = True) -> dict:
    return {"label": label, "enabled": bool(enabled), "tone": tone, "tip": tip,
            "action": {"id": action_id, "params": params}}


def ops_rows(ctx: Context, *, include_due: bool = False, max_rows: int = 40) -> dict:
    """操作台页要渲染的全部操作行 → `{"bulk": [...], "harvest": [...], "plant": [...],
    "factory": [...], "factory_rows": [...], "feed_factory": [...], "feed_factory_rows": [...]}`。

    2026-10-19 起**饲料厂单独一组**（`feed_factory*`）：工厂页不再列它，
    这组行挂在养殖页（饲料是养殖的上游，一锅 3 份、一份喂一只）。

    行的 schema（渲染层与热更新都按它走，见 `welove520._make_actions`）：

        {"key", "caption", "hint", "tone", "inputs": [{id,label,kind,options,value}], "buttons": [...]}

    `key` 是**稳定标识**（地块 ID / 作物 ID），热更新时按它判断「这一行还是不是原来那行」；
    行集合变了才重建这一块，否则只改字 —— 与看板其它区块同一套热更新纪律。
    """
    crops = crop_options(ctx)
    crop_input = {"id": "item_id", "label": "作物", "kind": "select",
                  "options": crops, "value": default_crop(ctx)}
    ripe = ripe_rows(ctx, include_due=include_due)
    empty = empty_rows(ctx)
    harvest_ok = bool(ripe)

    bulk = [
        {"key": "bulk-harvest", "tone": "ok" if harvest_ok else "idle",
         "caption": "收获 · 全部成熟地块",
         "hint": (f"{len(ripe)} 块可收" if harvest_ok else "当前没有可收的成熟地块"),
         "inputs": [{"id": "item_id", "label": "作物", "kind": "select",
                     "options": [{"value": "", "label": "（全部作物）"}] + crops, "value": ""}],
         "buttons": [
             _btn("收获全部成熟", "harvest.item", {}, tone="primary", enabled=harvest_ok,
                  tip="按作物分组，一种作物一条请求；每条发送前重取新 ts 并重算签名"),
             _btn("收获成熟（含已到期）", "harvest.item", {"include_due": True},
                  enabled=harvest_ok,
                  tip="额外把「报文时刻 + left_time <= 现在」的地块也算成熟 —— "
                      "快照较旧时用；这是推算值，默认不启用"),
         ]},
        {"key": "bulk-plant", "tone": "info" if empty else "idle",
         "caption": "种植 · 全部空地种满",
         "hint": (f"{len(empty)} 块空地 ｜ 身上金币 {_s('—' if ctx.wallet is None else ctx.wallet)}"
                  if empty else "当前没有空地（或快照里缺 x/y 坐标）"),
         "inputs": [crop_input],
         "buttons": [
             _btn("种满全部空地", "plant.all", {}, tone="primary", enabled=bool(empty),
                  tip="一次请求带上所有空地（farmlands 数组）；金币/等级不够会被前置校验拦住"),
         ]},
    ]

    harvests = []
    for row in ripe[:max_rows]:
        key = str(row.get("id"))
        crop = row.get("plant_item_id")
        ok, why = hv.maturity(row, ctx.base_ms, int(time.time() * 1000), include_due)
        # 2026-11-12 用户要求「更简洁」：坐标这类技术细节不再占行 —— 只留成熟状态。
        harvests.append({
            "key": f"harvest-{key}", "tone": "ok",
            "caption": f"地块 {key} ｜ {pl.field_label(crop)}",
            "hint": why if ok else "",
            "inputs": [],
            "buttons": [_btn("收获这块", "harvest.field", {"field_ids": [key]}, tone="primary",
                             tip="只收这一块；服务端一条请求只吃一个 item_id，"
                                 "混合作物的地块要分别收")],
        })

    plants = []
    for row in empty[:max_rows]:
        key = str(row.get("id"))
        # 2026-11-12 用户要求「更简洁」：坐标 / 朝向这类字段解释不再上界面。
        plants.append({
            "key": f"plant-{key}", "tone": "info",
            "caption": f"地块 {key} ｜ 空地",
            "hint": "",
            "inputs": [dict(crop_input, id="item_id")],
            "buttons": [_btn("种这块", "plant.field", {"field_ids": [key]}, tone="primary",
                             tip="地块 id / x / y 全部取自库里的当前快照")],
        })

    # ---- 工厂：一键收完工 + 逐厂（**饲料厂除外** → 归养殖页）----
    all_factories = factory_rows(ctx)
    # 2026-10-19 用户要求「饲料厂转移到养殖栏」：工厂页只管非饲料厂，
    # 饲料厂单独一组行挂到养殖页（`feed_factory` / `feed_factory_rows`）。
    feed_factories = [f for f in all_factories if fa.is_feed_factory(f.item_id)]
    factories = [f for f in all_factories if not fa.is_feed_factory(f.item_id)]
    factory_ready_total = sum(len(f.ready) for f in factories)
    factory_bulk = [{
        "key": "bulk-factory-harvest", "tone": "ok" if factory_ready_total else "idle",
        "caption": "工厂 · 收全部完工产品",
        "hint": (f"{len([f for f in factories if f.ready])} 座工厂有完工产品，"
                 f"共 {factory_ready_total} 锅"
                 if factory_ready_total else "还没有完工产品"),
        "inputs": [],
        "buttons": [_btn("收全部完工产品", "factory.harvest", {}, tone="primary",
                         enabled=bool(factory_ready_total),
                         tip="按工厂分组：一个工厂一条请求，同厂多个 product 合并发。"
                             "**不含饲料厂**（它在养殖页）")],
    }]

    factory_rows_out = _factory_cards(factories, ctx, max_rows=max_rows)

    # ---- 饲料厂（养殖的上游）：整厂收成品 + 逐厂卡片，挂在养殖页 ----
    feed_ready_total = sum(len(f.ready) for f in feed_factories)
    feed_factory_bulk: list[dict] = []
    if feed_factories:
        queue = sum(len(f.products) for f in feed_factories)
        slots = sum(int(f.capacity or 0) for f in feed_factories)
        feed_factory_bulk = [{
            "key": "bulk-feed-factory", "tone": "ok" if feed_ready_total else "idle",
            "caption": "饲料厂 · 收成品（一锅 3 份）",
            "hint": (f"{len(feed_factories)} 座 ｜ 队列 {queue}/{slots} ｜ "
                     f"完工 {feed_ready_total} 锅"
                     if feed_ready_total else
                     f"{len(feed_factories)} 座 ｜ 队列 {queue}/{slots} ｜ 还没有做完的饲料"),
            "inputs": [],
            "buttons": [_btn(f"收 #{f.id} 的成品", "factory.harvest.one",
                             {"factory_id": str(f.id)}, tone="primary",
                             enabled=bool(f.ready),
                             tip="只收这座饲料厂；一锅 3 份，收进仓库后下一拍就能喂")
                        for f in feed_factories],
        }]
    feed_factory_rows = _factory_cards(feed_factories, ctx, max_rows=max_rows,
                                       key_prefix="feed-factory")
    # ---- 动物：一键喂空闲 + 一键收产物 + 逐栏（每行标出「几只可喂 / 几只可收」）----
    animals_bulk: list[dict] = []
    animal_rows_out: list[dict] = []
    if ctx.store is not None:
        yard_list, animal_list = fa.animal_rows(ctx.store)
        # **养殖页唯一的分组口径**（`fa.yard_groups`）：角标「几栏几只」与逐栏操作的
        # 「可喂几只、可收几只」由同一个函数算，不可能再出现「页面说可收、操作说在产」。
        # （兽栏卡片 / 动物明细两张只读视图 2026-10-31 已按用户要求删除。）
        groups = fa.yard_groups(yard_list, animal_list)
        states: dict[str, int] = {}
        for animal in animal_list:
            state = fa.animal_state(animal)
            states[state] = states.get(state, 0) + 1
        idle = [a for a in animal_list if fa.animal_state(a) == fa.ST_IDLE]
        ready = [a for a in animal_list if fa.is_harvestable(a)]
        products = sorted({fa.animal_config(a.get("animal_item_id")).get("product_id")
                           for a in ready} - {None})
        state_text = "／".join(f"{fa.STATE_LABELS.get(k, k)} {v}" for k, v in sorted(states.items()))
        feed_ids = sorted({fa.animal_config(a.get("animal_item_id")).get("feed_id")
                           for a in idle} - {None})
        stock_text = "、".join(
            f"{fa.name_of(fid) or fid} 库存 {_s(fa.feed_stock(ctx.store, fid))}" for fid in feed_ids)
        animals_bulk = [{
            "key": "bulk-feed", "tone": "ok" if (idle or ready) else "idle",
            "caption": "动物 · 喂养空闲 / 收取产物",
            "hint": ((f"{len(idle)} 只可喂 ｜ {len(ready)} 只可收"
                      f"（{len(products)} 种产物：{'、'.join(fa.name_of(p) or str(p) for p in products[:4])}"
                      f"{' …' if len(products) > 4 else ''}） ｜ {state_text}"
                      + (f" ｜ {stock_text}" if stock_text else ""))
                     if animal_list else "当前快照里没有动物（先建栏 / 买动物）"),
            "inputs": [],
            "buttons": [
                _btn("喂养全部空闲", "animal.feed", {}, tone="primary", enabled=bool(idle),
                     tip="按物种分组，一个物种一条请求。请求里只有「产物 ID」，"
                         "饲料是服务端按产物配置的 material 扣的 —— 所以本地会先校验"
                         "品种↔产物↔饲料链、栏容量、饲料库存和动物状态，不过就不发"),
                _btn("收取全部产物", "animal.harvest", {}, tone="primary", enabled=bool(ready),
                     tip="按产物分组，一条请求一个 item_id（yards_info 是裸动物 ID 数组）。"
                         "只收「已经有产物」的动物；货仓放不下会被本地拦住"
                         "（客户端遇到仓库满也不发请求）。\n"
                         "**自动喂养**那一轮会按仓库里给这件产物设的「上限」截断"
                         "（`max_count`，0 = 不限）：现有 18、上限 20、可收 5 只 → 只收 2 只，"
                         "其余留在栏里；手动点这个按钮才是「有多少收多少」。"),
                _btn("自动喂养一轮", "animal.auto", {}, tone="plain", enabled=bool(idle),
                     tip="收饲料厂成品 → 喂空闲动物 → 缺的饲料去饲料厂排产"
                         "（**一锅 3 份**，受空位/原料/解锁等级限制）。"
                         "养殖页顶部的「自动喂养」开关就是定期跑这一条"),
            ],
        }]
        for group in groups:
            yard = group["yard"]
            yard_id = group["yard_id"]
            ycfg = fa.yard_config(yard.get("item_id"))
            yard_idle = group["idle"]
            yard_ready = group["ready"]
            detail = "／".join(f"{fa.STATE_LABELS.get(k, k)} {v}"
                              for k, v in sorted(group["states"].items())) or "空栏"
            flags = []
            flags.append(f"可喂 {len(yard_idle)} 只" if yard_idle else "没有可喂的")
            flags.append(f"可收 {len(yard_ready)} 只" if yard_ready else "没有可收的")
            animal_rows_out.append({
                "key": f"feed-yard-{yard_id}", "tone": "ok" if (yard_idle or yard_ready) else "idle",
                "caption": f"栏 {yard_id} ｜ {ycfg.get('name') or yard.get('item_id')}"
                           f"（{ycfg.get('animal_name') or ''}，{group['total']}"
                           f"/{group['capacity'] or '?'}）",
                "hint": f"{detail} ｜ " + " ｜ ".join(flags),
                "inputs": [],
                "buttons": [
                    _btn("喂这座栏的空闲动物", "animal.feed.yard", {"yard_id": yard_id},
                         tone="primary", enabled=bool(yard_idle),
                         tip="只喂这座栏里时空闲状态的动物；饲料不够会被前置校验拦住"),
                    _btn("收这座栏的产物", "animal.harvest.yard", {"yard_id": yard_id},
                         tone="plain", enabled=bool(yard_ready),
                         tip="只收这座栏里已经有产物的动物（一条请求一个产物 ID）"),
                ],
            })

    # ---- 订单：一键跑完 + 逐单（提交 / 领奖 / 删除）----
    order_bulk, order_rows_out, order_rule_rows = order_rows(ctx, max_rows=max_rows)
    # ---- 火车：一键跑一轮 + 每列车一块、每节车厢一行（装货 / 领取奖励）----
    train = train_rows(ctx)
    # ---- 仓库：库存监控 + 逐物品策略（谷仓 / 货仓分开）----
    # 逐物品**不按 max_rows 截断**：清单默认就是本段全集，截掉的那半截用户永远设不了。
    # 2026-10-29：改成**按分区一次算完**（谷仓/果园/养殖/货仓各取自己那一段），
    # 不再把 200 行全塞在谷仓页 —— 分 5 次各扫一遍会多烧 100ms，所以只遍历一次。
    warehouse_bulk, monitor_out = monitor_rows(ctx)
    # 果园花圃 / 蜂箱：一键 + **每棵/每丛/每箱一行**（2026-10-30 卡片墙已删，全量铺开）。
    # 这里**不吃 max_rows**：一棵一行就是这个页面的正文，截掉的那几棵永远看不到状态。
    orch = _orchard_ops(ctx)

    return {"bulk": bulk, "harvest": harvests, "plant": plants, "factory": factory_bulk,
            "factory_rows": factory_rows_out,
            "feed_factory": feed_factory_bulk, "feed_factory_rows": feed_factory_rows,
            "animal": animals_bulk, "animal_rows": animal_rows_out,
            "order": order_bulk, "order_rows": order_rows_out, "order_rules": order_rule_rows,
            "train_groups": train["groups"],
            "warehouse": warehouse_bulk, "monitor": monitor_out,
            "orchard": orch["bulk"], "orchard_rows": orch["rows"],
            "orchard_groups": orch["tree_groups"],
            "orchard_bush_rows": orch["bush_rows"],
            "orchard_bush_groups": orch["bush_groups"],
            "hive": orch["hive_bulk"], "hive_rows": orch["hive_rows"],
            "hive_groups": orch["hive_groups"],
            "fishery_rows": fishery_rows(ctx),
            "checkin": checkin_rows(ctx),
            "secretshop_offers": secret_shop_offer_rows(ctx),
            "truncated": {"harvest": max(0, len(ripe) - len(harvests)),
                          "plant": max(0, len(empty) - len(plants))}}


def _orchard_snapshot(ctx: Context | None) -> dict:
    """果园花圃的只读底子：库里的果树 / 花丛视图 + 库存 + 自己的 farm_id。

    **零发包** —— 全是读当前快照（`farm_terrain` 表）。`ctx` 为 None（自检/无库）时返回空。
    """
    store = getattr(ctx, "store", None) if ctx is not None else None
    if store is None:
        return {"trees": [], "bushes": [], "stock": {}, "farm_id": "", "store": None}
    stock = fte.stock_of(store)
    return {
        "trees": fte.views(fte.KIND_TREE, fte.rows_of(store, fte.KIND_TREE), stock=stock),
        "bushes": fte.views(fte.KIND_BUSH, fte.rows_of(store, fte.KIND_BUSH), stock=stock),
        "stock": stock, "farm_id": fte.farm_id_of(store), "store": store,
    }


def _orchard_find(snap: dict, kind: str, row_id: int) -> dict | None:
    pool = snap["trees"] if kind == fte.KIND_TREE else snap["bushes"]
    return next((one for one in pool if one["id"] == row_id), None)


def _hive_snapshot(ctx: Context | None) -> dict:
    """蜂箱的只读底子：库里 `kind='beehives'` 的行 → `farm_terrain.view()` 视图。

    **零发包**（与果园那一份同一套取数和同一份判据，只是 kind 不同）。
    """
    store = getattr(ctx, "store", None) if ctx is not None else None
    if store is None:
        return {"hives": [], "store": None}
    return {"hives": fte.views(fte.KIND_HIVE, fte.rows_of(store, fte.KIND_HIVE)),
            "store": store}


def _hive_find(snap: dict, row_id: int) -> dict | None:
    return next((one for one in snap["hives"] if one["id"] == row_id), None)


#: 逐棵行的排列顺序 —— **按种类分组、组内按地的位置**（2026-10-31 用户口径）。
#: 以前按状态排（待复活 → 可收 → 生长中 → 只能砍），一棵树一成熟就整块换位置，
#: 页面每 10 秒重算时行序一变，渲染层只能把整块重建（几十行按钮闪一下）。
#: 现在同一品种的树永远挨在一起、组内永远按 (y, x, id) 排 —— 状态变了只改文字。
ORCHARD_UNIT = {fte.KIND_TREE: "棵", fte.KIND_BUSH: "丛", fte.KIND_HIVE: "只"}


def _orchard_one_row(one: dict) -> dict:
    """一棵（丛）→ 一行：状态 ｜ 剩余生长时间 ｜ 收获次数 ｜ 按钮，全在同一行。

    2026-10-30 用户要求「每行显示状态-成熟/枯萎/待复活、剩余生长时间、收获次数，
    操作也集成在同一块」——所以这行不是「按钮列表」，而是**这棵树的全部信息**：
    左边说它现在怎么样（`farm_terrain.view()` 的 `state_text`，含倒计时），
    右边就是能对它做的事。生长中的树没有任何按钮（没可做的事，但状态还得看得见）。
    """
    kind = one["kind"]
    is_tree = kind == fte.KIND_TREE
    if is_tree:
        detail = one.get("summary") or ""          # 已收 3/4 次
    else:
        detail = f"花蜜 {one.get('collect_count')}/{fte.BUSH_FULL}"
    buttons: list[dict] = []
    if one.get("can_harvest"):
        buttons.append(_btn(
            "收获", "farm.orchard.harvest", {"point": one["point"]}, tone="primary",
            tip="`fruit/harvest` `{tree_id, item_id:<**产物** id>}` —— 苹果树交 205001 苹果；"
                "没熟 / 是花丛都一条都不发（花丛的花蜜在蜂箱收）"))
    if one.get("can_revive"):
        buttons.append(_btn(
            "复活", "farm.orchard.revive", {"point": one["point"]}, tone="primary",
            tip="`tree/revive` / `flowerbush/revive`，带自己的 `revive_farm_id`；"
                "复活机会一次用完 —— 复活后还能再收 1 次，收满就只能砍"))
    if one.get("can_request"):
        buttons.append(_btn(
            "请好友复活", "farm.orchard.request", {"point": one["point"]}, tone="plain",
            tip="`tree/requestRevive` / `flowerbush/requestRevive`（body 只有 id）；"
                "不消耗自己的复活机会"))
    if one.get("withered"):
        buttons.append(_btn(
            "砍伐（不可逆）", "farm.orchard.clean", {"point": one["point"]}, tone="danger",
            tip="`tree/clean` / `flowerbush/clean`：扣 1 件工具（优先绑定园艺刀 901007），"
                "**树/丛会永久消失**；工具不够本地就拦下"))
    bits = [one.get("state_text") or "", detail]
    return {
        "key": f"farm-orchard-{'tree' if is_tree else 'bush'}-{one['id']}",
        "tone": one.get("tone") or "info",
        # 名字本身就分得清（苹果树 / 蜂蜜花丛），三种地形又各占一块 —— 不用再加 `[果]` 前缀
        "caption": f"{one['name']} #{one['id']}",
        "hint": " ｜ ".join(bit for bit in bits if bit),
        "inputs": [],
        "buttons": buttons,
    }


def _hive_one_row(one: dict) -> dict:
    """一只蜂箱 → 一行：箱内蜜 / 蜜蜂 / 能不能收，收蜂糖按钮就在右边。"""
    buttons: list[dict] = []
    if one.get("can_harvest"):
        buttons.append(_btn(
            "收蜂糖", "farm.hive.harvest", {"point": one["point"]}, tone="primary",
            tip="`beehive/harvest`，body `{beehive_id, item_id:211001}`"
                "（2026-10-29 抓包逐字）：`item_id` 是**产物**蜂糖，不是蜂箱的 107001；"
                "**要满 100 才能收**，没满箱本地就拦下"))
    return {
        "key": f"farm-hive-{one['id']}",
        "tone": one.get("tone") or "info",
        "caption": f"{one['name']} #{one['id']}",
        "hint": one.get("state_text") or "",
        "inputs": [],
        "buttons": buttons,
    }


def _orchard_group(kind: str, item_id: int, members: list[dict]) -> dict:
    """同一品种的一群树/丛/箱 → 一个分组（标题写品种 + 数量 + 各自状态几棵，行是全量）。

    标题**只写品种与计数**：改状态只是文字变化（`_patch` 就地改），不动行序、不动结构。
    """
    unit = ORCHARD_UNIT.get(kind, "个")
    name = fte.item_label(item_id) if members else str(item_id)
    if kind == fte.KIND_TREE and name.split("（", 1)[0].endswith("丛"):
        unit = "丛"          # 玫瑰花丛 / 茶叶丛 也在 fruit_trees 段里，但叫「丛」更顺口
    counts: list[str] = []
    if kind == fte.KIND_HIVE:
        ready = sum(1 for one in members if one.get("can_harvest"))
        counts.append(f"满箱可收 {ready}")
        counts.append(f"箱内共 {sum(one.get('honey') or 0 for one in members)} 蜜")
        tone = "ok" if ready else "info"
    else:
        ripe = sum(1 for one in members if one.get("can_harvest"))
        revive = sum(1 for one in members if one.get("can_revive"))
        dead = sum(1 for one in members if one.get("withered"))
        if kind == fte.KIND_BUSH:
            counts.append(f"有花蜜 {len(members) - dead}")
            counts.append(f"枯竭 {dead}" + (f"（可复活 {revive}）" if revive else ""))
        else:
            if ripe:
                counts.append(f"可收 {ripe}")
            if revive:
                counts.append(f"待复活 {revive}")
            if dead - revive:
                counts.append(f"只能砍 {dead - revive}")
            if len(members) - dead - ripe:
                counts.append(f"生长中 {len(members) - dead - ripe}")
        tone = "ok" if ripe else ("warn" if revive or dead else "info")
    rows = [_hive_one_row(one) if kind == fte.KIND_HIVE else _orchard_one_row(one)
            for one in members]
    return {
        "key": f"{kind}-{item_id}", "item_id": item_id, "name": name, "tone": tone,
        "title": f"{name} · {len(members)} {unit}" + (" ｜ " + " · ".join(counts)
                                                     if counts else ""),
        "rows": rows,
    }


def _orchard_ops(ctx: Context | None, *, max_rows: int = 0) -> dict:
    """果园花圃的操作行：**一键 + 每棵/每丛/每箱一行**（状态与按钮在同一行）。

    历史（别再走回头路）：

    * 2026-10-30 之前是一个 59 项的大下拉 + 五个按钮挤一行 —— 窗口一窄，hint 竖着摞、
      按钮换行，整块变成又窄又长的一条（用户截图实锤）；
    * 2026-10-30 先改成「一键 + 只给有事可做的那些出行」，卡片墙留着；
    * 2026-10-30 用户再要求：「删除果树一棵树一张卡片部分，把所有果树花丛做成逐棵操作
      那种每行显示状态（成熟 / 枯萎 / 待复活）、剩余生长时间、收获次数，操作也集成在
      同一块，所有界面不收缩」→ **卡片墙整段删掉，改成每棵一行全量铺开**。

    `max_rows` **0 = 全量**（默认）。一棵一行就是这个页面的正文，截掉的那几棵
    永远看不到状态；要限流只能显式传 >0（自检用，按**每个品种**各截 N 行）。

    2026-10-31 用户要求：「按树种类分组，不要按状态分组」—— 一棵一行照旧，但**分组
    与排序只认品种**（苹果树一块、芒果树一块…），组内按 (y, x, id)（地上的位置）。
    好处有两个：一是看的时候品种成块、好数；二是状态变化不再让行跳位置（旧实现按
    状态排，一棵成熟就换档），渲染层就能一直走「只改文字」的热更新，不会整块重建闪烁。
    """
    empty = {"bulk": {}, "rows": [], "tree_groups": [], "bush_rows": [], "bush_groups": [],
             "hive_bulk": {}, "hive_rows": [], "hive_groups": []}
    snap = _orchard_snapshot(ctx)
    if snap["store"] is None:       # 自检 / 无库：不给行，界面显示空状态
        return empty
    o_trees, o_bushes = snap["trees"], snap["bushes"]
    o_points = o_trees + o_bushes
    o_ripe = [one for one in o_trees if one["ripe"]]
    o_revive = [one for one in o_points if one["can_revive"]]
    o_dead = [one for one in o_points if one["withered"]]
    if not o_points:
        o_hint = ("本号快照里没有果树 / 花丛（果树 106xxx 要 Lv15、花丛 108xxx 要 Lv39）"
                  "——「⟳ 获取最新数据」后再看")
        o_tone = "idle"
    else:
        o_hint = "｜".join(
            [f"果树 {len(o_trees)} 棵（可收 {len(o_ripe)} · 待复活 "
             f"{sum(1 for one in o_trees if one['can_revive'])}）",
             f"花丛 {len(o_bushes)} 丛（枯竭 "
             f"{sum(1 for one in o_bushes if one['withered'])}）"])
        o_tone = "ok" if o_ripe else ("warn" if o_dead else "info")
    orchard_bulk = {
        "key": "farm-orchard", "tone": o_tone,
        "caption": "果园花圃 · 收全部可收",
        "hint": o_hint,
        "inputs": [],
        "buttons": [_btn(f"收全部可收（{len(o_ripe)} 棵）", "farm.orchard.harvest_all", {},
                         tone="primary", enabled=bool(o_ripe),
                         tip="一棵一条 `fruit/harvest`，逐条发、第一次失败就停；"
                             "`item_id` 交的是**产物**（苹果树 205001），不是树的 106001")],
    }
    if not o_ripe and o_revive:
        orchard_bulk["hint"] += f"｜{len(o_revive)} 棵能复活（下面逐棵点）"

    def _split(pool: list[dict], kind: str, limit: int) -> list[dict]:
        """按品种切块 → `[{"key","item_id","name","title","tone","rows":[...]}]`。

        入参 `pool` 来自 `farm_terrain.views()`，已经按 (item_id, y, x, id) 排好 ——
        **这里不再重排**（重排就是行跳位置的来源）。组顺序就是品种的出现顺序（item_id 升序）。
        """
        groups: list[dict] = []
        for item_id in dict.fromkeys(one["item_id"] for one in pool):
            members = [one for one in pool if one["item_id"] == item_id]
            if limit:
                members = members[:limit]
            groups.append(_orchard_group(kind, item_id, members))
        return groups

    tree_groups = _split(o_trees, fte.KIND_TREE, max_rows)
    bush_groups = _split(o_bushes, fte.KIND_BUSH, max_rows)
    # ---- 蜂箱：一键（收全部满箱）+ 每箱一行 ----
    h_hives = _hive_snapshot(ctx)["hives"]
    h_ready = [one for one in h_hives if one["can_harvest"]]
    if not h_hives:
        h_hint = "本号快照里没有蜂箱（蜂箱 107001 要 Lv39）——「⟳ 获取最新数据」后再看"
        h_tone = "idle"
    else:
        h_hint = "｜".join([f"蜂箱 {len(h_hives)} 只（满箱可收 {len(h_ready)}）",
                            f"箱内共 {sum(one['honey'] for one in h_hives)} 蜜"])
        h_tone = "ok" if h_ready else "info"
    hive_bulk = {
        "key": "farm-hive", "tone": h_tone,
        "caption": "蜂箱 · 收全部满箱",
        "hint": h_hint,
        "inputs": [],
        "buttons": [_btn(f"收全部满箱的（{len(h_ready)} 只）", "farm.hive.harvest_all", {},
                         tone="primary", enabled=bool(h_ready),
                         tip="一只一条 `beehive/harvest`，逐条发、第一次失败就停。"
                             "满箱才收（100 蜜），不把 16 小时一份的产出拆碎")] if h_ready else [],
    }
    hive_groups = _split(h_hives, fte.KIND_HIVE, max_rows)
    return {"bulk": orchard_bulk,
            "rows": [row for group in tree_groups for row in group["rows"]],
            "tree_groups": tree_groups,
            "bush_rows": [row for group in bush_groups for row in group["rows"]],
            "bush_groups": bush_groups,
            "hive_bulk": hive_bulk,
            "hive_rows": [row for group in hive_groups for row in group["rows"]],
            "hive_groups": hive_groups}


def _fishery_snapshot(ctx: Context | None) -> dict:
    """鱼饵垂钓的只读底子：周期状态 + 渔场/鱼饵厂 + 库存 + 上下限。**零发包**。

    周期状态来自全景 `msg_type=104`（库里的 `raw_segment`），叠上「发包后当场回写」的
    那份覆盖值；库存与上下限走 `store_policy`（与仓库页同一份口径）。
    """
    store = getattr(ctx, "store", None) if ctx is not None else None
    empty = {"state": ffi.state(None), "fishery": None, "bait_factory": None,
             "stock": {}, "policies": {}, "store": None}
    if store is None:
        return empty
    try:
        policies = sp.policies(store)
    except Exception:  # noqa: BLE001
        policies = {}
    return {"state": ffi.state_of(store), "fishery": ffi.fishery(store),
            "bait_factory": ffi.bait_factory(store), "stock": ffi.stock_of(store),
            "policies": policies, "store": store}


def checkin_rows(ctx: Context | None = None) -> list[dict]:
    """「每日想你」与「经营」组各页共用的操作行（一次算 12 行，按 key 分页挂）。

    2026-10-20 起鸟巢 / 市场 / 小动物 / 火车 / 熊猫侦探社搬去「经营」组各自的页面：
    `farm-nest` / `farm-market` / `farm-npc` / `farm-train` / `farm-panda` 五行由
    `welove520.attach_actions()` 按页取走，`checkin` 页只留前 5 行
    （打卡 / 爱情树 / 农场签到 / 宝箱 / 广告）。
    2026-10-30 果园花圃 / 蜂箱**不再走这里**：`farm-orchard` / `farm-hive` 改成
    一键 + 逐棵/逐箱（`ops_rows()` 的 `orchard` / `orchard_rows` / `hive` /
    `hive_rows`），由 `attach_actions()` 挂到果园花圃页 —— 大下拉在窄窗口会
    摞成狭长一条，用户要求参考农田改版。

    与农场按钮的区别只有一个：前两行走**小程序链路**（mp / tree，无 sig），
    但预演 → 确认 → 后台线程 → 落盘 → 就地刷新是同一条路。
    """
    state = checkin_mod.load_state()
    punched = checkin_mod.today_punched(state)
    punch = state.get("punch") or {}
    month = state.get("month") or {}
    tree = state.get("tree") or {}
    updated = str(state.get("updated_at") or "")
    if state:
        hint = (f"今天已经想过了{('（' + punch['at'] + '）') if punch.get('at') else ''} ｜ "
                f"本月 {month.get('punched', 0)}/{month.get('elapsed', 0)} 天 ｜ "
                f"状态更新于 {updated or '—'}")
    else:
        hint = "本机还没有打卡数据：先「只刷新」把月历读回来，或直接「今天想你」"
    punch_row = {
        "key": "checkin-punch", "tone": "ok" if not punched else "idle",
        "caption": "每日想你 · 今天",
        "hint": hint,
        "inputs": [],
        "buttons": [
            _btn("今天想你", "checkin.daily", {}, tone="primary", enabled=not punched,
                 tip="发一条 POST /v1/mp/daily/miss（form_id=0）—— 会真的打卡；"
                     "顺带把本月月历、纪念日读回来。今天已经打过时按钮置灰（不重复发）"),
            _btn("只刷新（不打卡）", "checkin.refresh", {}, tone="plain",
                 tip="my/info + 本月/上月打卡记录 + 纪念日 + 爱情树状态："
                     "全是只读请求，一条写操作都没有"),
        ],
    }
    if tree:
        tree_hint = (f"Lv{tree.get('level')} ｜ 爱心 {tree.get('hearts')}/{tree.get('heart_capacity')}"
                     f" ｜ 肥料剩 {tree.get('fertilizer_left')} 次")
        if tree.get("needs_water") or tree.get("needs_sun"):
            tree_hint += " ｜ " + "、".join(
                name for flag, name in ((tree.get("needs_water"), "需浇水"),
                                        (tree.get("needs_sun"), "需晒太阳")) if flag)
    else:
        tree_hint = "还没读过爱情树状态（跑一次就会把等级/爱心/肥料记下来）"
    tree_row = {
        "key": "checkin-tree", "tone": "info",
        "caption": "爱情树 · 日常",
        "hint": tree_hint,
        "inputs": [],
        "buttons": [
            _btn("爱情树 · 一键日常", "checkin.tree", {}, tone="plain",
                 tip="登录奖励 → 浇水/晒太阳（缺才发）→ 随机/容器爱心 → 按剩余次数施肥。"
                     "会真的发包（含模拟广告领加倍），每件事单独成败"),
        ],
    }
    farm = fsig.state_of()
    farm_signed = fsig.signed_today(farm)
    if farm:
        farm_hint = (f"{'今天已签到' if farm_signed else '今天还没签'}"
                     f"（服务端 today {farm.get('today') or '—'}） ｜ "
                     f"我连签 {farm.get('lasting_days', 0)} 天 ｜ "
                     f"对方 {farm.get('lover_lasting_days', 0)} 天 ｜ "
                     f"补签卡 {farm.get('card_count', 0)}/{farm.get('lover_card_count', 0)} ｜ "
                     f"更新于 {farm.get('updated_at') or '—'}")
    else:
        farm_hint = ("还没签过农场：点一次「农场签到」把 8 天记录读回来"
                     "（签到接口本身就带记录，没有第二条只读接口）")
    farm_row = {
        "key": "farm-signin", "tone": "ok" if farm_signed else "info",
        "caption": "农场 · 每日签到",
        "hint": farm_hint,
        "inputs": [],
        "buttons": [
            _btn("农场签到" if not farm_signed else "重读签到记录", "farm.signin", {},
                 tone="primary" if not farm_signed else "plain",
                 tip=("一条 POST /v1/game/farm/signin（农场 sig 签名，本地算，不依赖 App）。"
                      "服务端按天记一次，已签再发只会把最新记录读回来；"
                      "响应 msg_type=119 带 8 天双人记录 / 连签 / 补签卡")),
        ],
    }
    box_seg = fgb.state_of()
    box = box_seg.get("box") or {}
    if box.get("present") and box.get("free"):
        box_hint = (f"场上有免费宝箱（box_id={box.get('box_id')}，0 彩虹币） ｜ "
                    f"上次开了 {box_seg.get('opened', 0)} 个"
                    f"（+{box_seg.get('exp_total', 0)} 经验）")
        box_tone, box_label = "ok", "开免费宝箱"
    elif box.get("present"):
        box_hint = (f"场上有宝箱但要 {box.get('cost')} 个彩虹币 —— 不会自动开 ｜ "
                    f"更新于 {box_seg.get('checked_at') or '—'}")
        box_tone, box_label = "warn", "查宝箱（不花币）"
    elif box_seg:
        box_hint = f"上次查的时候场上没有宝箱 ｜ 更新于 {box_seg.get('checked_at') or '—'}"
        box_tone, box_label = "info", "查宝箱"
    else:
        box_hint = "还没查过：先拉一次全景（只读）看有没有箱子"
        box_tone, box_label = "info", "查宝箱"
    giftbox_row = {
        "key": "farm-giftbox", "tone": box_tone,
        "caption": "农场 · 宝箱",
        "hint": box_hint,
        "inputs": [],
        "buttons": [
            _btn(box_label, "farm.giftbox", {}, tone="primary" if box.get("free") else "plain",
                 tip=("先拉只读全景 `/v1/game/farm/panorama` 看 msg_type=2.gift_box："
                      "为空=没箱子，cost_rainbow_coin=0=免费，>0=要花彩虹币。"
                      "**只开 0 币的**，遇到收费箱立刻停、一条写请求都不发")),
        ],
    }
    ad_seg = far.state_of()
    # 口径与「总览 · 广告视频剩余」/ 广告卡片完全一致：都走 `far.lefts_of()`
    # （优先 ⟳ 取数同步的 `lefts_now`，退回落盘）。这里以前读 `lefts_after` ——
    # 那是「上次领完之后」的余量，领过一轮就恒为 0，于是卡片写「还剩 4 次」、
    # 这一行写「两类都是 0 次」（2026-10-20 用户实测）。
    ad_lefts = far.lefts_of(ad_seg)
    ad_view = ad_lefts.get("ad_video_left_count")
    ad_energy = ad_lefts.get("ad_obtain_accelerate_energy_count")
    ad_stamp = ad_seg.get("lefts_at") or ad_seg.get("checked_at") or "—"
    if ad_view or ad_energy:
        ad_hint = (f"还能领：随机奖励 {ad_view if ad_view is not None else '?'} 次 ｜ "
                   f"体力 {ad_energy if ad_energy is not None else '?'} 次 ｜ "
                   f"次数更新于 {ad_stamp}")
        ad_tone, ad_label = "ok", "领广告奖励"
    elif ad_seg:
        ad_hint = (f"现在两类都是 0 次（次数更新于 {ad_stamp}）"
                   f" ｜ {far.rewrite_item_codes(ad_seg.get('message')) or '—'}")
        ad_tone, ad_label = "info", "重查广告次数"
    else:
        ad_hint = "还没查过：先拉一次全景（只读）看 ad_leftcounts 还剩几次"
        ad_tone, ad_label = "info", "查广告次数"
    ad_row = {
        "key": "farm-ad", "tone": ad_tone,
        "caption": "农场 · 广告奖励",
        "hint": ad_hint,
        "inputs": [],
        "buttons": [
            _btn(ad_label, "farm.ad", {}, tone="primary" if (ad_view or ad_energy) else "plain",
                 tip=("先拉只读全景 `/v1/game/farm/panorama`，读 msg_type=172.ad_leftcounts；"
                      "次数为 0 的那类一条都不发，然后逐条领 "
                      "`ad-video/view`（随机奖励）与 `ad-video/obtain/accEnergy`（体力 +60），"
                      "直到服务端回 20150「广告数量不足」")),
        ],
    }
    nest_seg = fnest.state_of()
    nest_ready = [n for n in nest_seg.get("nests") or [] if n.get("ready")] if nest_seg else []
    nest_pieces = sum(int(n.get("count") or 0) for n in nest_ready)
    if nest_ready:
        nest_hint = (f"现成可收 {len(nest_ready)} 巢 / {nest_pieces} 件 ｜ "
                     + "、".join(str(n.get("item_id")) for n in nest_ready))
        nest_tone, nest_label = "ok", "收鸟巢"
    elif nest_seg:
        flying = [n for n in nest_seg.get("nests") or [] if n.get("active")]
        nest_hint = (f"{len(flying)} 巢在攒，暂无现成存量 ｜ "
                     f"更新于 {nest_seg.get('checked_at') or '—'}")
        nest_tone, nest_label = "info", "查鸟巢"
    else:
        nest_hint = "还没查过：先拉一次 nestlist（只读）看哪几巢有存量"
        nest_tone, nest_label = "info", "查鸟巢"
    nest_row = {
        "key": "farm-nest", "tone": nest_tone,
        "caption": "农场 · 鸟巢",
        "hint": nest_hint,
        "inputs": [],
        "buttons": [
            _btn(nest_label, "farm.nest", {}, tone="primary" if nest_ready else "plain",
                 tip=("先拉只读 `/v1/game/farm/gardennest/nestlist`，看每巢 "
                      "currCount/limitCount 与 status（0 飞行中 / 1 已满 / 2 空巢）；"
                      "currCount>0 的巢逐个 `/gardennest/collect`，**不等满**；"
                      "空巢与没产出的巢一个请求都不发")),
        ],
    }
    # ---- 农场市场：刷新点查货架 + 按名单买（金币下限 = 用户要的那个可设定变量）----
    market_segment = fmkt.state_of()
    market_watch = fmkt.load_watch()
    market_items = market_segment.get("items") or []
    market_live = [item for item in market_items if not item.get("sold_out")]
    watch_ids = {entry["item_id"] for entry in market_watch.get("items") or []}
    market_hits = [item for item in market_live if item["item_id"] in watch_ids]
    keep_gold = int(market_watch.get("min_gold_keep") or 0)
    gold_last = market_segment.get("gold_before")
    if market_segment:
        bits = [f"下次刷新 {fmkt.refresh_text(market_segment.get('next_refresh_ms'))}"
                f"（{fmkt.refresh_in(market_segment.get('next_refresh_ms'))}）",
                f"{len(market_live)}/{len(market_items)} 格在售"]
        if gold_last is not None:
            bits.append(f"金币 {gold_last}")
        bits.append(f"名单 {len(watch_ids)} 种 / 下限 {keep_gold}"
                    if keep_gold else f"名单 {len(watch_ids)} 种 / 不限下限")
        if market_segment.get("buys"):
            bits.append(f"上次买 {len(market_segment['buys'])} 格 / "
                        f"{market_segment.get('gold_spent') or 0} 币")
        market_hint = "｜".join(bits)
    else:
        market_hint = ("还没查过市场：先点「查市场」拉一次只读货架"
                       "（会带回 next_refresh_time，之后按它定时）")
    if market_hits:
        market_tone = "ok"
        market_button = "查市场并按名单买"
    elif market_segment:
        market_tone = "info"
        market_button = "查市场"
    else:
        market_tone, market_button = "info", "查市场"
    market_options = [{"label": f"{item['name']}×{item['count']}"
                                f"（{item['coin']} 币｜槽位 {item['slot']}）",
                       "value": str(item["item_id"])}
                      for item in (market_live or market_items)]
    if not market_options:
        market_options = [{"label": "（先查一次市场才有物品可选）", "value": ""}]
    market_row = {
        "key": "farm-market", "tone": market_tone,
        "caption": "农场 · 市场（刷新后按名单买）",
        "hint": market_hint,
        "inputs": [
            {"id": "min_gold_keep", "kind": "spin", "label": "金币下限",
             "value": str(keep_gold), "minimum": 0, "maximum": 9_999_999,
             "step": 100, "width": 90,
             "tip": "买完后金币余额低于这个数就不买（0 = 不限）。"
                    "预算按「余额 − 已花」一格一格扣，不是每格各判一次。改完自动保存。"},
            {"id": "item_id", "kind": "select", "label": "物品",
             "options": market_options, "width": 200,
             "tip": "货架上现有的物品（来自上一次查询）。选好后点「加入名单」/「移出名单」。"
                    "名单顺序 = 优先级：钱不够全买时先买排在前面的。"},
        ],
        "autosave_action": {"label": "自动保存",
                            "action": {"id": "farm.market.keep", "params": {}}},
        "buttons": [
            _btn("加入名单", "farm.market.watch", {"op": "add"}, tone="plain",
                 tip="把选中的物品写进 market_watch.json（只改本地文件，不发包）。"
                     "排在名单末尾 —— 名单顺序就是优先级"),
            _btn("移出名单", "farm.market.watch", {"op": "remove"}, tone="plain",
                 tip="把选中的物品从名单里删掉（只改本地文件，不发包）"),
            _btn(market_button, "farm.market", {}, tone="primary",
                 tip="先查货架（只读，带回 next_refresh_time）→ 再读金币余额（只读全景）→ "
                     "按名单逐格 market/buy（`id=槽位号`）。"
                     "售罄 / 不在名单 / 买完低于金币下限的格子一个请求都不发"),
        ],
    }
    # ---- 农场小动物找物品：名单内完成、名单外取消（只动已到场的单）----
    npc_segment = fnpc.state_of()
    npc_watch = fnpc.load_watch()
    npc_orders = npc_segment.get("orders") or []
    npc_arrived = [one for one in npc_orders if one.get("arrived")]
    npc_waiting = [one for one in npc_orders if not one.get("arrived")]
    npc_ids = {entry["item_id"] for entry in npc_watch.get("items") or []}
    npc_hits = [one for one in npc_arrived if fnpc.matches(one, npc_watch)[0]]
    if npc_hits:
        npc_hint = (f"{len(npc_hits)} 单可交｜"
                    + "、".join(f"槽{one['slot']} {one['item_text']}" for one in npc_hits[:3]))
        npc_tone, npc_button = "ok", "查订单并按名单处理"
    elif npc_orders:
        bits = []
        if npc_arrived:
            bits.append(f"{len(npc_arrived)} 单已到场")
        if npc_waiting:
            bits.append(f"{len(npc_waiting)} 单等小动物"
                        + (f"（最近的 {npc_waiting[0].get('wait_text') or '—'}）")
                        if npc_waiting else "")
        bits.append(f"名单 {len(npc_ids)} 种" + ("（空 → 一单都不动）" if not npc_ids else ""))
        bits.append(f"更新于 {npc_segment.get('checked_at') or '—'}")
        npc_hint = "｜".join(bits)
        npc_tone, npc_button = "info", "查订单"
    else:
        npc_hint = ("还没查过小动物订单：先拉一次全景（只读）看订单池"
                    "（`msg_type=16`）与仓库库存")
        npc_tone, npc_button = "info", "查订单"
    npc_options: list[dict] = []
    seen_ids: set[int] = set()
    for one in npc_orders:
        for item in one.get("items") or []:
            if item["item_id"] in seen_ids:
                continue
            seen_ids.add(item["item_id"])
            npc_options.append({"label": fnpc.item_label(item["item_id"]),
                                "value": str(item["item_id"])})
    for entry in npc_watch.get("items") or []:
        if entry["item_id"] not in seen_ids:
            seen_ids.add(entry["item_id"])
            npc_options.append({"label": fnpc.item_label(entry["item_id"]),
                                "value": str(entry["item_id"])})
    if not npc_options:
        npc_options = [{"label": "（先查一次订单才有物品可选）", "value": ""}]
    npc_row = {
        "key": "farm-npc", "tone": npc_tone,
        "caption": "农场 · 小动物找物品（名单内完成 / 名单外取消）",
        "hint": npc_hint,
        "inputs": [
            {"id": "item_id", "kind": "select", "label": "物品",
             "options": npc_options, "width": 200,
             "tip": "订单池里出现过的物品 + 名单里已有的。选好后点「加入名单」/「移出名单」。"},
        ],
        "buttons": [
            _btn("加入名单", "farm.npc.watch", {"op": "add"}, tone="plain",
                 tip="把选中的物品写进 npc_order_watch.json（只改本地文件，不发包）"),
            _btn("移出名单", "farm.npc.watch", {"op": "remove"}, tone="plain",
                 tip="把选中的物品从名单里删掉（只改本地文件，不发包）"),
            _btn(npc_button, "farm.npc", {}, tone="primary",
                 tip="先拉只读全景（`msg_type=16` 订单池 + `msg_type=3` 库存）→ "
                     "只处理**已到场**的单（`appear_left_time<=0`；"
                     "未到场的 complete/refuse 都会回 20095）→ "
                     "名单内且库存够的 npc/order/complete（rainbow_coin=0，绝不花彩虹币）；"
                     "名单外的 npc/order/refuse 腾槽。名单空 → 一单都不动"),
        ],
    }
    # ---- 农场火车：车厢状态监控 + 领奖 + 装箱 + 缺货排产 ----
    train_segment = ftr.state_of()
    train_watch = ftr.load_watch()
    train_list = train_segment.get("trains") or []
    train_ready = sum(len(one.get("ready_slots") or []) for one in train_list)
    train_empty = sum(len(one.get("empty_slots") or []) for one in train_list)
    train_ids = {entry["item_id"] for entry in train_watch.get("items") or []}
    if train_segment:
        bits = [f"{len(train_list)} 列车"]
        if train_ready:
            coin = sum(one.get("coin") or 0 for one in train_list)
            exp = sum(one.get("exp") or 0 for one in train_list)
            bits.append(f"{train_ready} 节可领（约 +{coin} 金币 +{exp} 经验）")
        if train_empty:
            bits.append(f"{train_empty} 节待装")
        gaps = train_segment.get("demand") or {}
        if gaps:
            bits.append("缺 " + "、".join(f"{ftr.item_name(item_id)}×{count}"
                                         for item_id, count in list(gaps.items())[:3]))
        bits.append(f"名单 {len(train_ids)} 种" if train_ids else "名单不限种类")
        bits.append(f"更新于 {train_segment.get('checked_at') or '—'}")
        train_hint = "｜".join(bits)
    else:
        train_hint = ("还没查过火车：先点「查火车」拉一次只读全景"
                      "（`msg_type=127` 火车 + `msg_type=3` 库存）")
    train_options: list[dict] = []
    train_seen: set[int] = set()
    for one in train_list:
        for box in one.get("boxes") or []:
            if not box.get("item_id") or box["item_id"] in train_seen:
                continue
            train_seen.add(box["item_id"])
            train_options.append({"label": ftr.item_label(box["item_id"]),
                                  "value": str(box["item_id"])})
    for entry in train_watch.get("items") or []:
        if entry["item_id"] not in train_seen:
            train_seen.add(entry["item_id"])
            train_options.append({"label": ftr.item_label(entry["item_id"]),
                                  "value": str(entry["item_id"])})
    if not train_options:
        train_options = [{"label": "（先查一次火车才有物品可选）", "value": ""}]
    train_tone = "ok" if (train_ready or train_empty) else "info"
    train_row = {
        "key": "farm-train", "tone": train_tone,
        "caption": "农场 · 火车（领奖 / 自动装箱 / 缺货排产）",
        "hint": train_hint,
        "inputs": [
            {"id": "item_id", "kind": "select", "label": "物品",
             "options": train_options, "width": 200,
             "tip": "车厢需求里出现过的物品 + 名单里已有的。"
                    "⚠ 名单为空 = 车厢要什么装什么；填了名单只装名单里的。"},
        ],
        "buttons": [
            _btn("加入名单", "farm.train.watch", {"op": "add"}, tone="plain",
                 tip="把选中的物品写进 train_watch.json（只改本地文件，不发包）。"
                     "加入后**只装名单里的物品**"),
            _btn("移出名单", "farm.train.watch", {"op": "remove"}, tone="plain",
                 tip="从名单里删掉（只改本地文件）。删空后恢复「不限种类」"),
            _btn("跑一轮火车", "farm.train", {}, tone="primary",
                 tip="先拉只读全景（`msg_type=127` 车厢状态 + `msg_type=3` 库存）→ "
                     "`box_status=2` 的车厢按列车 `collect` 领奖（多节一次传）→ "
                     "`train_status=0` 且库存够的车厢 `containerize` 装箱"
                     "（`rainbow_coin=0`，缺货本地拦下）→ "
                     "仍缺的按车厢需求量排产（临时不看物品上限）"),
        ],
    }
    # ---- 熊猫侦探社：有结果就买，没结果就找（花金币买，绝不自动雇佣）----
    panda_segment = fpd.state_of()
    panda_info = (panda_segment.get("info") or {}) if panda_segment else {}
    panda_watch = fpd.load_watch()
    panda_target = fpd.target_item(panda_watch)
    panda_offers = panda_segment.get("offers") or []
    panda_ids = {entry["item_id"] for entry in panda_watch.get("items") or []}
    if not panda_segment:
        panda_hint = ("还没查过熊猫侦探社：先拉一次只读全景（`msg_type=29`）看"
                      "雇佣 / 睡觉 / 结果")
        panda_tone, panda_button = "info", "查侦探社"
    elif not panda_info.get("hired"):
        panda_hint = "未雇佣 —— 想用就点「雇佣 1 天」（15 彩虹币，自动化里绝不自动雇佣）"
        panda_tone, panda_button = "warn", "查侦探社"
    elif panda_info.get("sleeping"):
        panda_hint = (f"小熊猫睡觉中，{fpd.fmt_duration(panda_info.get('sleep_left_ms'))}后醒"
                      f"（{fpd.fmt_clock(panda_info.get('wake_at_ms'))}）｜"
                      + (f"目标 {fpd.item_label(panda_target)}" if panda_target
                         else "名单空 = 不自动寻找"))
        panda_tone, panda_button = "idle", "查侦探社"
    elif panda_info.get("has_result"):
        best = panda_offers[0] if panda_offers else {}
        panda_hint = (f"{len(panda_offers)} 档待买｜最多 {best.get('count')} 件 / "
                      f"{best.get('coin')} 金币｜到 {fpd.fmt_clock(panda_info.get('result_deadline_ms'))} 过期"
                      if panda_offers else
                      "有结果但没有报价（在游戏里找的）—— 买不了，只能放弃或等过期")
        panda_tone, panda_button = "ok", "买数量最多那档"
    else:
        panda_hint = ("可以寻找｜" + (f"目标 {fpd.item_label(panda_target)}" if panda_target
                                     else "名单空 —— 先用下面「设为要找的物品」选一件")
                      + f"｜名单 {len(panda_ids)} 种")
        panda_tone, panda_button = ("ok" if panda_target else "warn"), "寻找 + 买"
    panda_options: list[dict] = []
    panda_seen: set[int] = set()
    for entry in panda_watch.get("items") or []:
        panda_seen.add(entry["item_id"])
        panda_options.append({"label": f"{entry['name']}（{entry['item_id']}）"
                                       + ("｜当前目标" if entry["item_id"] == panda_target else ""),
                              "value": str(entry["item_id"])})
    # 下拉 = 配表**全表**（道具 / 家具 / 鱼 / 木材 / 素材…全列，不受等级和页签限制）。
    # 以前只列客户端两个页签（谷仓 ∪ 仓库）还按等级筛，绑定斧头 901005 / 绑定木锯
    # 901006 / 电锯 905005 这些根本选不到 —— 可 `panda/find` 只认 item_id，能搜。
    for item in fpd.findable_items(stock=(panda_segment.get("stock") or {})):
        if item["item_id"] in panda_seen:
            continue
        panda_seen.add(item["item_id"])
        panda_options.append({"label": item["label"], "value": str(item["item_id"])})
    if not panda_options:
        panda_options = [{"label": "（配表没加载出来，先刷新一次）", "value": ""}]
    panda_buttons = [
        _btn("设为要找的物品", "farm.panda.watch", {"op": "target"}, tone="primary",
             tip="把选中的物品设为这一轮要找的目标（写 panda_watch.json，不发包）。"
                 "不在名单里会自动加进去"),
        _btn("加入名单", "farm.panda.watch", {"op": "add"}, tone="plain",
             tip="只写本地名单，不改变当前目标"),
        _btn("移出名单", "farm.panda.watch", {"op": "remove"}, tone="plain",
             tip="从名单里删掉（只改本地文件）。删空 = 什么都不找"),
        _btn(panda_button, "farm.panda", {}, tone="primary",
             tip="先拉只读全景（`msg_type=29`）→ 睡觉中 / 没雇佣就停 → "
                 "有结果就 `panda/buy` 买**数量最多**那档；没结果就按目标 `panda/find`，"
                 "拿到报价再买（`buy` 的参数是那一档的 `id`，不是 item_id）→ "
                 "买前用 max_coin 与金币余额挡一遍，挡完一个不剩就一条都不发"),
    ]
    if panda_segment and not panda_info.get("hired"):
        panda_buttons.append(
            _btn("雇佣 1 天（15 彩虹币）", "farm.panda.hire", {"hire_id": 1}, tone="danger",
                 tip="**手动**雇佣：`panda/hire` hire_id=1，花 15 彩虹币管 1 天"
                     "（5 天 60 / 10 天 100）。自动化里永远不会自己调这个"))
    panda_row = {
        "key": "farm-panda", "tone": panda_tone,
        "caption": "熊猫侦探社（找物 / 买数量最多那档）",
        "hint": panda_hint,
        "inputs": [
            {"id": "item_id", "kind": "select", "label": "物品",
             "options": panda_options, "width": 240, "searchable": True,
             "tip": f"可寻找物品 = 配表**全表**（{len(panda_options)} 项：道具 / 家具 / 鱼 / "
                    "木材 / 素材 / 家具全列，不经等级、不看页签）—— `panda/find` 只认 "
                    "item_id，绑定斧头 / 木锯这些也能搜。这个下拉**能直接打字**"
                    "（打物品名或 id 都行，按包含匹配；打完在弹窗里点一项最稳）。"
                    "前面几条是名单里已有的；"
                    "〔N件〕= 仓里现在有几件。选好后点「设为要找的物品」"},
        ],
        "buttons": panda_buttons,
    }
    # ---- 鱼饵垂钓：鱼饵工厂 + 熊猫垂钓大师（`fishery/fish`）----
    # 周期状态在全景 `msg_type=104`（库里 `raw_segment`，**不额外查询**），
    # 可钓判据 = `left_time <= 0` 且本周期没钓满 2 次（`farm_fishery.state`）。
    fs = _fishery_snapshot(ctx)
    f_state = fs["state"]
    f_stock = fs["stock"]
    if fs["store"] is None:
        f_hint = "没有可用数据库：读不到垂钓周期与诱饵库存（去顶部「⟳ 获取最新数据」）"
        f_tone = "idle"
    elif fs["fishery"] is None:
        f_hint = (f"快照里没有「熊猫垂钓大师」（{ffi.BUILDING_FISHERY}，Lv27）"
                  "—— 建好这页才有用")
        f_tone = "idle"
    else:
        bits = [f_state["state_text"],
                f"渔场队列 {len(fs['fishery'].products or [])}/{fs['fishery'].capacity}"]
        ready_now = len(fs["fishery"].ready or [])
        if ready_now:
            bits.append(f"可收 {ready_now} 件")
        bait_ready = len(getattr(fs["bait_factory"], "ready", []) or [])
        if bait_ready:
            bits.append(f"鱼饵厂可收 {bait_ready} 件")
        bait_bits = []
        for seafood in ffi.SEAFOODS:
            bait_id = ffi.bait_of(seafood)
            bait_bits.append(f"{ffi.item_name(seafood)} 存 {f_stock.get(seafood, 0)}"
                             f" ｜ 诱饵 {f_stock.get(bait_id, 0) if bait_id else '?'}")
        bits.append(" ｜ ".join(bait_bits))
        f_hint = " ｜ ".join(bits)
        f_tone = "ok" if f_state["can_fish"] else "idle"
    # 2026-11-12 用户要求「简化，括号内的不要」：下拉只留名称，库存看逐项监控行。
    f_options = [{"label": str(ffi.item_name(seafood)), "value": str(seafood)}
                 for seafood in ffi.SEAFOODS]
    # 手动收获按钮：两处任一有「已完工」的产物才点亮（在产的点不动，点了也只会本地拦下）
    f_ready = sum(len(getattr(house, "ready", []) or [])
                  for house in (fs["fishery"], fs["bait_factory"]) if house is not None)
    fishery_buttons = [
        _btn("钓一次", "farm.fishery.fish", {}, tone="primary",
             tip="`fishery/fish`，body `fishery_id + seafood_id + rainbow_coin=undefined`"
                 "（2026-10-29 抓包逐字）。一次耗 1 份对应诱饵、10 秒后完工，"
                 "然后用 `factory/harvest` 收（自动一轮会自己收）。"
                 "周期没到 / 本周期已钓满 2 次 / 槽位被占 / 诱饵不足 → 本地一条都不发。"),
        _btn("自动一轮", "farm.fishery.auto", {}, tone="primary",
             tip="固定顺序：收已完工 → 钓（最多 2 次/周期）→ 每次等 10 秒再收 → "
                 "诱饵低于下限在鱼饵厂排产。判据全读服务端 `left_time` / `fish_count`，"
                 "下一周期 = `op_time + left_time`（本地可算）。"),
        _btn("收获已完工", "farm.fishery.harvest", {},
             tone="ok" if f_ready else "plain", enabled=bool(f_ready),
             tip="手动收获（2026-10-31 用户要求）：**渔场 + 鱼饵厂各一条** `factory/harvest`，"
                 "只收已完工的（在产的点不动）。`rainbow_coin=0`，纯收益；"
                 "渔场只有 1 个槽位，收走才排得进下一条钓。"
                 "只想收不想再钓时点这个，不用跑整轮。"),
    ]
    fishery_row = {
        "key": "farm-fishery", "tone": f_tone,
        "caption": "鱼饵垂钓",
        "hint": f_hint,
        "inputs": [
            {"id": "seafood_id", "kind": "select", "label": "钓哪种",
             "options": f_options, "width": 360,
             "tip": "`seafood_id` 是**要钓的海鲜**（鱼肉 207001 / 龙虾 207002 / "
                    "小鸭羽毛 207003），不是诱饵：诱饵按配置表的 `material` 自动配对"
                    "（鱼饵→鱼肉、虾诱饵→龙虾、鸭饲料→小鸭羽毛）"},
        ],
        "buttons": fishery_buttons,
    }
    # ---- 神秘商店：彩券 / 水晶兑换（每天 20:00 刷新，2026-10-31 新增）----
    ss_segment = fss.state_of()
    ss_offers = ss_segment.get("offers") or []
    ss_watch = fss.load_watch()
    ss_stock = fss.stock_of(ctx.store) if ctx is not None and ctx.store is not None else {}
    ss_live = [one for one in ss_offers if int(one.get("buy_left") or 0) != 0]
    ss_coupon = sum(int(ss_stock.get(one, 0) or 0) for one in fss.COUPON_IDS)
    ss_crystal = sum(int(ss_stock.get(one, 0) or 0) for one in fss.CRYSTAL_IDS)
    ss_names = {entry["item_id"] for entry in ss_watch.get("items") or []}
    if ss_segment:
        ss_hint = (f"{fss.offers_text(ss_offers)} ｜ 下次刷新 "
                   f"{fss.fmt_refresh(ss_segment.get('next_refresh_ms'))}"
                   f" ｜ 彩券 {ss_coupon} / 水晶 {ss_crystal}")
    else:
        ss_hint = ("还没查过神秘商店 —— 点「只刷新」拉一次（只读） ｜ "
                   f"彩券 {ss_coupon} / 水晶 {ss_crystal}")
    ss_hint += (f" ｜ 名单 {len(ss_names)} 件 ｜ "
                f"扭蛋券 {'开' if ss_watch.get('gacha') else '关'}"
                f"（保底 彩券 {ss_watch.get('coupon_floor')} / "
                f"水晶 {ss_watch.get('crystal_floor')}）")
    # 一行挤 4 输入 + 4 按钮会被压成狭长一条（2026-10-31 用户实拍，§105 同款问题）——
    # 拆成两行：「开关与保底」（自动保存的三个控件）/「刷新与兑换」（两个按钮）。
    # 名单的加入 / 移出改在**物品卡片**上点（2026-10-31 用户口径：
    # 「点击卡片直接添加到购买名单，不再走下拉框 + 加入名单按钮」）。
    secret_shop_row = {
        "key": "farm-secretshop", "tone": "ok" if ss_live else "info",
        "caption": "神秘商店（彩券 910001~5 · 水晶 911001~5）",
        "hint": ss_hint,
        "inputs": [
            {"id": "gacha", "kind": "select", "label": "扭蛋券", "width": 78,
             "options": [{"value": "1", "label": "开"}, {"value": "0", "label": "关"}],
             "value": "1" if ss_watch.get("gacha") else "0",
             "tip": "扭蛋券（200005，两个商店都有、不限次）**独立判定**：\n"
                    "开 → 彩券 / 水晶够、且换完不低于下面两个保底，就自动换（会重复换，"
                    f"单轮最多 {fss.DEFAULT_MAX_BUYS} 次）；\n"
                    "关 → 一次都不换，名单里放了它也不换（两套判定互不影响）。"},
            {"id": "coupon_floor", "kind": "spin", "label": "彩券保底", "width": 78,
             "value": str(ss_watch.get("coupon_floor") or 0), "minimum": 0,
             "maximum": 999, "step": 1,
             "tip": "换扭蛋券之后，**每种颜色**的彩券至少留这么多；低于它就不换。\n"
                    "0 = 不保底（有多少换多少）。只约束扭蛋券 —— 名单里的普通物品不受影响。"},
            {"id": "crystal_floor", "kind": "spin", "label": "水晶保底", "width": 78,
             "value": str(ss_watch.get("crystal_floor") or 0), "minimum": 0,
             "maximum": 999, "step": 1,
             "tip": "同上，作用于水晶（911001~911005）每种颜色。"},
        ],
        "autosave_action": {"label": "自动保存",
                            "action": {"id": "farm.secretshop.floors", "params": {}}},
    }
    secret_shop_list_row = {
        "key": "farm-secretshop-list", "tone": "info",
        "caption": "刷新与兑换（名单在下面的物品卡片上点：已在名单 → 点击移出，未在 → 点击加入）",
        "hint": ("「只刷新」是一条只读 secretshop（每天 20:00 刷新）；"
                 "「自动兑换一轮」按名单 + 保底判定，`rainbow_coin` 恒 0。"),
        "buttons": [
            _btn("只刷新（不兑换）", "farm.secretshop.query", {}, tone="plain",
                 tip="发一条只读 secretshop，把两个商店的商品与 buy_count_left 落盘；"
                     "**一条兑换都不发**。每天 20:00 刷新，刷新后再看一次更准。"),
            _btn("自动兑换一轮", "farm.secretshop", {}, tone="primary",
                 enabled=bool(ss_watch.get("enabled")),
                 tip="拉商店（只读）→ 读本地库存 → 按名单 + 扭蛋券保底判定 → 逐条兑换。\n"
                     "判定：已兑完（buy_count_left=0）跳过 → 扭蛋券看开关与保底 → 在不在名单 → "
                     "够不够钱（按本轮已花逐笔扣）→ 单轮上限。真失败就停，不硬打后面的。\n"
                     "`rainbow_coin` 恒 0 —— 绝不用彩虹币补差价。"),
        ],
    }
    return [punch_row, tree_row, farm_row, giftbox_row, ad_row, nest_row,
            market_row, npc_row, train_row, panda_row, fishery_row,
            secret_shop_row, secret_shop_list_row]


def secret_shop_offer_rows(ctx: Context) -> list[dict]:
    """「神秘商店 · 逐件兑换」—— 商店里每件商品一行（够钱才点亮兑换按钮）。

    数据来自上一次只读 `secretshop` 的落盘（`checkin_state.json` 的 `farm_secretshop`
    段）+ 本地库存 —— 这一页自己**不发包**。
    """
    segment = fss.state_of()
    offers = segment.get("offers") or []
    stock = fss.stock_of(ctx.store) if ctx is not None and ctx.store is not None else {}
    rows: list[dict] = []
    for one in fss.offer_rows(offers, stock):
        rows.append({
            "key": f"secretshop-{one['shop']}-{one['item_id']}",
            "tone": "ok" if one["affordable"] else "idle",
            "caption": (f"{one['shop_label']} ｜ {one['name']}（{one['item_id']}）"
                        f"×{one['count']}" + (" ｜ 扭蛋券" if one["gacha"] else "")),
            "hint": f"花 {fss.cost_text(one['cost'])} ｜ {one['state']}",
            "inputs": [],
            "buttons": [_btn("兑换", "farm.secretshop.buy",
                             {"shop": one["shop"], "item_id": str(one["item_id"])},
                             tone="primary" if one["affordable"] else "plain",
                             enabled=bool(one["affordable"]),
                             tip="`type=商店号`（1 彩券 / 2 水晶）+ `item_id=要买的东西` + "
                                 "`rainbow_coin=0`（抓包逐字）。\n"
                                 "本地先挡三道：已兑完 / 货币不够 / 不在商店列表里 —— "
                                 "挡下来一条都不发。")],
        })
    return rows


def action_log_rows(ctx: Context, limit: int = 20) -> list[list[str]]:
    """最近的操作流水（收获 + 种植 + 工厂 + 动物合并，供界面审计「这些按钮到底做了什么」）。"""
    if ctx.store is None:
        return []
    harvests = [dict(row, _kind="收获") for row in ctx.store.harvest_log(limit=limit)]
    plants = [dict(row, _kind="种植") for row in ctx.store.plant_log(limit=limit)]
    factories = [dict(row, _kind={"harvest": "工厂收获", "produce": "工厂生产",
                                  "cancel": "工厂取消"}.get(row.get("kind"), "工厂?"))
                 for row in ctx.store.factory_log(limit=limit)]
    animals = [dict(row, _kind={"harvest": "动物收取"}.get(row.get("kind"), "动物喂养"))
               for row in ctx.store.animal_log(limit=limit)]
    orders = [dict(row, _kind={"submit": "订单提交", "reward": "订单领奖",
                               "refuse": "订单删除"}.get(row.get("kind"), "订单?"))
              for row in ctx.store.order_log(limit=limit)]
    merged = sorted(harvests + plants + factories + animals + orders,
                    key=lambda r: (pl.num(r.get("op_time")) or 0, pl.num(r.get("id")) or 0),
                    reverse=True)[:limit]
    rows = []
    for row in merged:
        kind = row["_kind"]
        when = pl.num(row.get("op_time")) or 0
        if kind == "动物喂养":
            rows.append([
                kind,
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when / 1000)) if when else "—",
                f"栏 {row.get('yard_id')} ｜ 动物 {row.get('animal_id')}",
                f"{pl.field_label(row.get('animal_item_id'))} → 产物 "
                f"{pl.field_label(row.get('product_id'))}",
                (f"饲料 -{_s(row.get('feed_count'))} × "
                 f"{row.get('feed_id')} {row.get('feed_name') or ''} ｜ "
                 f"left_time={_s(row.get('left_time'))}"),
                str(row.get("source") or "—"),
            ])
            continue
        if kind.startswith("订单"):
            if kind == "订单领奖":
                detail = (f"金币 +{_s(row.get('gold_inc'))} ｜ 经验 +{_s(row.get('exp_inc'))}"
                          + (f" ｜ 额外 +{_s(row.get('gold_bonus'))}/+{_s(row.get('exp_bonus'))}"
                             if (pl.num(row.get("gold_bonus")) or 0)
                             or (pl.num(row.get("exp_bonus")) or 0) else ""))
            elif kind == "订单提交":
                detail = (f"交货 {row.get('items_cost') or '—'}"
                          f" ｜ 收益预期 金币 {_s(row.get('coin'))} / 经验 {_s(row.get('exp'))}")
            else:
                detail = f"删掉（不扣货不给收益）｜ 原本 金币 {_s(row.get('coin'))} / 经验 {_s(row.get('exp'))}"
            rows.append([
                kind,
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when / 1000)) if when else "—",
                f"槽 {_s(row.get('slot'))} ｜ 单 {_s(row.get('order_id'))}",
                f"买家 {_s(row.get('buyer'))} ｜ 下单收益 金币 {_s(row.get('coin'))} / 经验 {_s(row.get('exp'))}",
                detail,
                str(row.get("source") or "—"),
            ])
            continue
        if kind.startswith("工厂"):
            if kind == "工厂收获":
                detail = (f"×{_s(row.get('count'))} ｜ 经验 +{_s(row.get('exp_inc'))}")
            elif kind == "工厂取消":
                detail = (f"退还 {_s(row.get('material_cost')) or '—'}"
                          f" ｜ 取消时 left_time={_s(row.get('left_time'))}")
            else:
                detail = (f"left_time={_s(row.get('left_time'))}"
                          f" ｜ 扣料 {_s(row.get('material_cost')) or '—'}")
            rows.append([
                kind,
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when / 1000))
                if when else "—",
                f"工厂 {row.get('factory_id')}",
                f"product {row.get('product_id')} = {pl.field_label(row.get('item_id'))}",
                detail,
                str(row.get("source") or "—"),
            ])
            continue
        rows.append([
            kind,
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when / 1000)) if when else "—",
            str(row.get("field_id") or "—"),
            pl.field_label(row.get("item_id")),
            (f"×{_s(row.get('count'))} ｜ 经验 +{_s(row.get('exp_inc'))}" if kind == "收获"
             else f"金币 -{_s(row.get('gold_cost'))} ｜ left_time={_s(row.get('left_time'))}"),
            str(row.get("source") or "—"),
        ])
    return rows


# ============================================================================
# 五、预演（dry-run）：算清「将要发生什么」，绝不发包
# ============================================================================

@dataclass
class Preview:
    """一次操作的预演结果 —— 确认弹窗、CLI 打印、自检都看这一个对象。"""

    action: dict
    title: str = ""
    lines: list[str] = field(default_factory=list)       # 选到了什么、分几条请求
    problems: list[str] = field(default_factory=list)    # 前置校验；非空 → 不许发
    notes: list[str] = field(default_factory=list)       # 跳过 / 截断说明（不阻断）
    expected: list[str] = field(default_factory=list)    # 预期效果（回写后会变成什么）
    requests: list[dict] = field(default_factory=list)   # [{label, body, request_text, ts, signing}]
    targets: object = None                               # hv.Target 列表 / pl.Plan / 补账清单
    origin: str = ""
    base_ms: int = 0
    local: bool = False                                  # True = 只写本地库/配置，不发任何请求

    @property
    def sendable(self) -> bool:
        return not self.problems and (bool(self.requests) or self.local)

    def request_text(self) -> str:
        chunks = []
        for entry in self.requests:
            chunks.append(f"── {entry['label']}\n    明文 d = {entry.get('signing','')}\n"
                          f"{entry.get('request_text','')}")
        return "\n\n".join(chunks) or "（没有要发的请求）"

    def summary(self) -> str:
        head = f"{self.title}：{self.lines[0] if self.lines else ''}"
        tail = f" ｜ 前置校验 {len(self.problems)} 项未通过" if self.problems else " ｜ 前置校验通过"
        return head.rstrip("：") + tail


def _request_entry(label: str, batch, token: str | None = None) -> dict:
    """把一条将要发出的请求整理成展示用的条目。

    `signing_payload`（明文 d）里含 access_token 原值，展示前与 `request_text` 一起打码 ——
    界面上会出现这一栏（截图 / 投屏时不至于把凭证泄出去），真发包用的是 `batch.body` 原值。
    """
    try:
        real = credentials.resolve_token(token)
        signing = batch.signing_payload.replace(real, credentials.mask(real))
    except SystemExit:              # 取不到凭证：那也轮不到展示（plan_batch 会先报错）
        signing = batch.signing_payload
    return {"label": f"{label}  ts={batch.ts}", "ts": batch.ts, "body": batch.body,
            "request_text": batch.request_text, "signing": signing}


def _crop_id(params: dict) -> int | None:
    value = pl.num(params.get("item_id"))
    return int(value) if value is not None else None


def _prepare_harvest(action: dict, ctx: Context) -> Preview:
    """收获预演：选地 → 分组 → 前置校验 → 逐条算请求（每条新 ts / 新签名）。"""
    params = dict(action.get("params") or {})
    include_due = bool(params.get("include_due"))
    field_ids = tuple(str(x) for x in (params.get("field_ids") or ()))
    item_id = _crop_id(params)
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)

    if params.get("item_id") in (None, "") and action["id"] == "harvest.item":
        # 界面上「只收这种作物」留空 = 全收（与 harvest.ripe 等价）
        item_id = None
    if action["id"] == "harvest.ripe":
        field_ids, item_id = (), None

    # 订单缺的货先收：块数上限 / 仓库余量只够收一部分时，按 item_id 顺序收一堆
    # 订单不要的就白收了（2026-10-19 用户反馈）。读不到订单就按原顺序，不影响收货。
    try:
        priority_ids = ol.priority_items(ctx.store)
    except Exception:      # noqa: BLE001
        priority_ids = []
    # `max_fields=0` = 不限（2026-10-20 用户要求：农田收获不要设上限轮次）——
    # 成熟的都排进来；仓库余量还会拦住装不下的（硬发会被 20007 整批拒）。
    targets, notes = hv.select_targets(ctx.rows, field_ids=field_ids, item_id=item_id,
                                      include_due=include_due, base_ms=ctx.base_ms,
                                      max_fields=hv.DEFAULT_MAX_FIELDS, store=ctx.store,
                                      priority_ids=priority_ids)
    preview.notes = list(notes)
    if not targets:
        preview.problems.append(
            "没有可收的地块：指定的地块不在当前快照里、或还没成熟（left_time>0）"
            if field_ids else "当前快照里没有成熟地块（left_time<=0）")
        return preview

    # 0 = 不限条数；只有显式配置了正数才截断
    if hv.DEFAULT_MAX_BATCHES > 0 and len(targets) > hv.DEFAULT_MAX_BATCHES:
        preview.notes.append(f"需要 {len(targets)} 条请求，超过单次上限 {hv.DEFAULT_MAX_BATCHES}；"
                            f"本次只发前 {hv.DEFAULT_MAX_BATCHES} 条（按作物 ID 排序），"
                            "剩下的收了这批再来一次")
        targets = targets[:hv.DEFAULT_MAX_BATCHES]
    preview.targets = targets

    preview.problems += hv.precheck(targets, ctx.rows, base_ms=ctx.base_ms,
                                    include_due=include_due, store=ctx.store)
    if ctx.base_ms and (time.time() * 1000 - ctx.base_ms) > 10 * 60 * 1000:
        preview.notes.append(f"⚠ 快照已是 {(time.time() * 1000 - ctx.base_ms) / 60000:.0f} 分钟前的，"
                             "地块可能已被收走 —— 更稳的做法是先在顶部点「⟳ 获取最新数据」")

    total = sum(len(t.rows) for t in targets)
    preview.lines.append(f"共 {total} 块地 → {len(targets)} 条请求（同作物合并）")
    for target in targets:
        preview.lines.append(f"  · {target.describe()}")
    preview.lines.append(f"数据来源：{ctx.origin}")

    for target in targets:
        try:
            batch = hv.plan_batch(target, token=ctx.token, fv=ctx.fv)
            hv.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        except SystemExit as exc:                     # 没有凭证 / 内部不自洽
            preview.problems.append(str(exc).strip())
            return preview
        preview.requests.append(_request_entry(f"{pl.field_label(target.item_id)} "
                                               f"{len(target.rows)} 块", batch,
                                               ctx.token))
    preview.expected = [
        f"{total} 块地 → 空地（plant_item_id/plant_time=-1，left_time 删键）",
        f"仓库入库：{sum(t.expect_count for t in targets)} 件",
        f"经验 +{sum(t.expect_exp for t in targets)}（累加进基础段 total_exp/level_exp）",
        f"每块地一条 harvest_log 流水 + 若干 mutation（改动可回溯）",
    ]
    return preview


def _prepare_plant(action: dict, ctx: Context) -> Preview:
    """种植预演：挑空地 → 按每条最多 12 块分批 → 前置校验 → 逐条算请求。

    分批口径与设备端一致（#21685 实证：17 块空地拆 12+5 两条请求），
    超过单次条数上限（`pl.DEFAULT_MAX_BATCHES`）的排不进来并明确说明。
    """
    params = dict(action.get("params") or {})
    field_ids = tuple(str(x) for x in (params.get("field_ids") or ()))
    item_id = _crop_id(params)
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if item_id is None:
        preview.problems.append("没有选作物（界面上的「作物」下拉为空）")
        return preview

    all_empty = action["id"] == "plant.all"
    picked, notes = pl.pick_fields(ctx.rows, field_ids=field_ids, all_empty=all_empty,
                                   max_fields=pl.DEFAULT_MAX_FIELDS)
    preview.notes = list(notes)
    if not picked:
        preview.problems.append("没有可种的地块（不是空地 / 缺坐标 / 快照里没有这些地块）")
        return preview

    plans = pl.chunk_plans(int(item_id), picked)
    if len(plans) > pl.DEFAULT_MAX_BATCHES:
        cap = pl.DEFAULT_MAX_BATCHES * pl.DEFAULT_BATCH_FIELDS
        skipped = picked[cap:]
        picked = picked[:cap]
        plans = pl.chunk_plans(int(item_id), picked)
        preview.notes.append(
            f"需要 {len(pl.chunk_plans(int(item_id), picked + skipped))} 条请求，"
            f"超过单次上限 {pl.DEFAULT_MAX_BATCHES} 条；本次只种前 {cap} 块，"
            f"剩 {len(skipped)} 块收完这批再来一次（或用 CLI --max-batches 调大）")

    plan_all = pl.Plan(item_id=int(item_id), rows=picked)
    preview.targets = plans                       # ← 现在是 Plan 列表（每条请求一个）
    preview.problems += pl.precheck(picked, ctx.rows, item_id=plan_all.item_id, store=ctx.store,
                                    base_ms=ctx.base_ms)
    if ctx.base_ms and (time.time() * 1000 - ctx.base_ms) > 10 * 60 * 1000:
        preview.notes.append(f"⚠ 快照已是 {(time.time() * 1000 - ctx.base_ms) / 60000:.0f} 分钟前的，"
                             "地块可能已被种上 —— 更稳的做法是先在顶部点「⟳ 获取最新数据」")
    preview.lines.append(plan_all.describe())
    preview.lines.append(f"数据来源：{ctx.origin}")

    try:
        for plan in plans:
            batch = pl.plan_batch(plan, token=ctx.token, fv=ctx.fv)
            pl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"{pl.field_label(plan.item_id)} {plan.count} 块", batch, ctx.token))
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview
    preview.expected = [
        f"{plan_all.count} 块空地 → {pl.field_label(plan_all.item_id)}"
        f"（分 {len(plans)} 条请求，每条最多 {pl.DEFAULT_BATCH_FIELDS} 块；"
        f"left_time={_s(plan_all.expect_left_time)}ms ≈ {pl.human_ms(plan_all.expect_left_time)}、"
        "plant_source 原样回写）",
        f"金币 -{plan_all.expect_gold}（批量响应常不带 gold_cost，按配置表 plant_cost×块数 记账）",
        f"plant_time = op_time + 生长时长 - 响应里的 left_time（复刻客户端 onPlant）",
        f"每块地一条 plant_log 流水 + 若干 mutation（改动可回溯）",
    ]
    return preview


def _prepare_animal_feed(action: dict, ctx: Context) -> Preview:
    """喂养预演：选可喂动物 → 按物种分桶 → **本地三重校验** → 逐条算请求。

    ⚠ 喂养请求**不带饲料**（`item_id` 是动物产物，服务端按产物配置的 `material[0]` 扣料），
    所以这里的校验比别的动作更要紧：品种↔产物↔饲料链必须一致、饲料必须够、动物必须空闲。
    """
    params = dict(action.get("params") or {})
    yard_ids = tuple(str(x) for x in ([params.get("yard_id")] if params.get("yard_id") else []))
    animal_ids = tuple(str(x) for x in (params.get("animal_ids") or ()))
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：喂养要能对账饲料与动物，拒绝执行")
        return preview

    yards, animals = fa.animal_rows(ctx.store)
    preview.targets = []
    if not animals:
        preview.problems.append("当前快照里没有动物 —— 先点「⟳ 获取最新数据」或建栏买动物")
        return preview

    picked, notes = fa.pick_animals(animals, yard_ids=yard_ids, animal_ids=animal_ids,
                                    all_idle=True, max_animals=fa.DEFAULT_MAX_ANIMALS)
    preview.notes = list(notes)
    if not picked:
        states: dict[str, int] = {}
        for animal in animals:
            state = fa.animal_state(animal)
            states[state] = states.get(state, 0) + 1
        detail = "／".join(f"{fa.STATE_LABELS.get(k, k)} {v}" for k, v in sorted(states.items()))
        preview.problems.append(f"没有空闲（可喂）的动物：{detail or '快照里没有动物'} —— "
                                "生产中/待收/已过期的动物都不喂（喂了白扣饲料）")
        return preview

    plans, group_notes = fa.group_by_product(picked, max_batches=fa.DEFAULT_MAX_BATCHES)
    preview.notes += group_notes
    preview.targets = plans
    for plan in plans:
        preview.lines.append(plan.describe())
    preview.lines.append(f"数据来源：{ctx.origin}")

    # ---- 本地校验（品种↔产物↔饲料链 / 串栏 / 容量 / 饲料库存），任一不过就不发 ----
    # 饲料这一项按三量口径说清：现有多少、在产多少、到底该等还是该去生产（quantity.py）
    factories = fl.load_factories(ctx.store)
    total_problems: list[str] = []
    for plan in plans:
        q = qty.measure(plan.feed_id, plan.feed_need, store=ctx.store,
                        factories=factories, category=fa.FEED_CATEGORY)
        preview.lines.append("饲料：" + q.describe(label=fa.label_of(plan.feed_id)))
        total_problems += [f"[{plan.product_id}] {item}" for item in
                           fa.precheck(plan, animals=animals, yards=yards, store=ctx.store,
                                       base_ms=ctx.base_ms, quantity=q)]
    preview.problems += total_problems
    if total_problems:
        return preview

    try:
        for plan in plans:
            batch = fa.plan_batch(plan, token=ctx.token, fv=ctx.fv)
            fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"{plan.cfg.get('name') or plan.species_id} {plan.count} 只 "
                f"→ 产物 {plan.product_id}", batch, ctx.token))
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview

    need = sum(p.feed_need for p in plans)
    feed_bits = "、".join(f"{p.feed_id} {p.cfg.get('feed_name') or ''} ×{p.feed_need}"
                         for p in plans)
    preview.expected = [
        f"{sum(p.count for p in plans)} 只动物 → 进入生产"
        f"（last_feed_time = 响应里的 op_time，left_time 按「喂养 + 产出 − op_time」写回）",
        f"饲料 -{need}：{feed_bits}（**以响应里的 items_cost 为准**扣仓库）",
        f"每只动物一条 animal_log 流水 + 若干 mutation（改动可回溯）",
        "注：请求里只有产物 ID，饲料是服务端按产物配置的 material 扣的 —— "
        "所以上面这几项一致性校验必须在本地先过",
    ]
    return preview


def _prepare_animal_auto(action: dict, ctx: Context) -> Preview:
    """自动喂养一轮的预演：`收饲料厂成品 → 喂空闲 → 缺的排产`（三条腿各算各的请求）。

    与手点「喂养全部空闲」的区别：
    * 饲料不够时**不会整轮卡住** —— 先喂能喂的，缺的那部分换成饲料厂排产请求；
    * 排产按 `ceil(缺口 / 每锅份数)` 算，饲料一锅 **3 份**（配置表 `quantity`）；
    * 只收**饲料厂里的饲料**，别的工厂/产品一概不碰。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：自动喂养要读库存、写回动物状态，拒绝执行")
        return preview
    yards, animals = fa.animal_rows(ctx.store)
    if not animals:
        preview.problems.append("当前快照里没有动物 —— 先点「⟳ 获取最新数据」或建栏买动物")
        return preview

    # 订单最缺的产物先收：货仓可能只剩一两格，按 item_id 顺序收一堆鸡蛋对订单没用
    # （2026-10-18：7 张单全缺牛奶，货仓 74/75 只空 1 格 —— 只收 1 只时必须收牛奶）。
    try:
        priority: list[int] = ol.priority_items(ctx.store)
    except Exception:      # noqa: BLE001
        priority = []
    plan = fa.plan_auto_round(ctx.store, now_ms=int(time.time() * 1000), priority=priority)
    preview.notes += plan.notes
    preview.problems += plan.problems
    preview.lines += plan.describe()
    # 三量快照：需求 / 现有 / 待收 / 在产 各多少，缺口几个锅 —— 一眼看出为什么不再排产
    for feed_id, q in sorted(plan.quantities.items()):
        preview.lines.append("饲料：" + q.describe(label=fa.label_of(feed_id)))
    if plan.empty:
        if not preview.problems:
            waiting = {fid: q for fid, q in plan.quantities.items() if q.waiting}
            if waiting:
                # 有动物要喂，但饲料全在厂里还没到货 —— 这不是「没动物」，更不该再排产
                bits = "、".join(q.describe(label=fa.label_of(fid), need=False)
                                 for fid, q in sorted(waiting.items()))
                preview.problems.append(
                    f"空闲动物在等饲料到货（{bits}）—— 本轮不喂、也不重复排产，"
                    "等饲料厂完工收进来后自动继续")
                return preview
            states: dict[str, int] = {}
            for animal in animals:
                state = fa.animal_state(animal)
                states[state] = states.get(state, 0) + 1
            detail = "／".join(f"{fa.STATE_LABELS.get(k, k)} {v}" for k, v in sorted(states.items()))
            # 「全都在产」不是「没事干」—— 要说清什么时候出产物，否则界面上
            # 「没有要喂的动物」看着像通道停了（用户就是这么判断「有没有在生产」的）。
            producing = int(states.get(fa.ST_PRODUCING, 0))
            if producing and producing == len(animals):
                soon = min((fa.animal_left_ms(a) for a in animals
                            if fa.animal_left_ms(a) is not None), default=None)
                when = ""
                if soon is not None and soon > 0:
                    mins = max(1, round(soon / 60000))
                    when = f"，最近一只约 {mins} 分钟后出产物"
                preview.problems.append(
                    f"{producing} 只都在生产{when} —— 现在不用喂，到点会自动收产物进仓库")
                return preview
            preview.problems.append(f"没有要喂的动物（{detail or '快照里没有动物'}）："
                                    "只有「空闲」的才喂；有产物的先去收")
        return preview

    # ---- 喂养部分照常走本地三重校验，但饲料按「现有 + 本轮会收进来的」算 ----
    for feed_plan in plan.feeds:
        q = plan.quantities.get(int(feed_plan.feed_id or 0)) \
            or qty.measure(feed_plan.feed_id, feed_plan.feed_need, store=ctx.store,
                           category=fa.FEED_CATEGORY)
        have = int(fa.feed_stock(ctx.store, feed_plan.feed_id) or 0) \
            + int(plan.incoming.get(feed_plan.feed_id, 0))
        preview.problems += [f"[{feed_plan.product_id}] {item}" for item in
                             fa.precheck(feed_plan, animals=animals, yards=yards,
                                         store=ctx.store, base_ms=ctx.base_ms,
                                         feed_have=have, quantity=q)]

    try:
        # **先收动物产物**：产物到点后不会自己进仓库，不先收，下面「喂」「排产」全是空转。
        # 容量不再本地硬拦（件数口径不准，服务端实测收到 77/75）：只出软提示，
        # 真放不下由服务端回 20007，走软退避。硬拦会自锁成死循环（见 trim_to_room）。
        said_cap = False
        for animal_plan in plan.animal_harvest:
            blocked = fa.harvest_precheck(animal_plan, animals=animals, yards=yards,
                                          store=ctx.store, base_ms=ctx.base_ms)
            if blocked:
                preview.notes.append(
                    f"收 {fa.name_of(animal_plan.product_id)} {animal_plan.count} 只先跳过："
                    + "；".join(blocked))
                continue
            if not said_cap:
                hint = fa.capacity_hint(animal_plan, store=ctx.store)
                if hint:
                    preview.notes.append(hint)
                    said_cap = True
            batch = fa.plan_harvest_batch(animal_plan, token=ctx.token, fv=ctx.fv)
            fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"收动物产物 {fa.name_of(animal_plan.product_id)} "
                f"{animal_plan.count} 只", batch, ctx.token))
        for target in plan.harvest:
            batch = fl.plan_harvest(target, token=ctx.token, fv=ctx.fv)
            fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"收饲料厂 {target.name} #{target.id} {len(target.ready)} 锅", batch, ctx.token))
        for feed_plan in plan.feeds:
            batch = fa.plan_batch(feed_plan, token=ctx.token, fv=ctx.fv)
            fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"喂 {feed_plan.cfg.get('name') or feed_plan.species_id} "
                f"{feed_plan.count} 只 → 产物 {feed_plan.product_id}", batch, ctx.token))
        for produce in plan.produces:
            # 一条 factory/produce = **一锅**（不是「一批」）：要 3 锅就发 3 条
            for pot in range(int(produce.batches)):
                batch = fl.plan_produce(produce.factory, produce.feed_id,
                                        token=ctx.token, fv=ctx.fv)
                fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
                preview.requests.append(_request_entry(
                    f"排产 {produce.factory.name} ← {fa.label_of(produce.feed_id)} "
                    f"第 {pot + 1}/{produce.batches} 锅（每锅 {produce.yield_per} 份）",
                    batch, ctx.token))
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview

    preview.targets = {"animal_harvest": plan.animal_harvest,
                       "harvest": plan.harvest, "feeds": plan.feeds,
                       "produces": plan.produces, "incoming": dict(plan.incoming)}
    want = sum(p.feed_need for p in plan.feeds)
    made = sum(p.total for p in plan.produces)
    pots = sum(int(p.batches) for p in plan.produces)
    preview.lines.append(f"共 {len(preview.requests)} 条请求："
                         f"收动物 {len(plan.animal_harvest)} / 收饲料 {len(plan.harvest)} / "
                         f"喂 {len(plan.feeds)} / 排产 {pots} 锅")
    if plan.incoming:
        preview.lines.append("本轮收进饲料：" + "、".join(
            f"{fa.label_of(fid)} {count} 份" for fid, count in sorted(plan.incoming.items())))
    preview.expected = [
        f"动物产物入库（按响应 items_inc；{len(plan.animal_harvest)} 条请求，"
        "仓满时那一条会跳过并写明原因）",
        f"饲料厂成品出队 → 入库（category={fa.FEED_CATEGORY}，按响应 items_inc）",
        f"{sum(p.count for p in plan.feeds)} 只动物进入生产（last_feed_time=op_time），"
        f"扣饲料 {want} 份（以响应 items_cost 为准）",
        f"饲料厂排产 {sum(p.batches for p in plan.produces)} 锅 → 将来产出 {made} 份"
        "（一锅 3 份；`left_time` 按响应回写，完工后下一轮自动收进来再喂）",
        "每条请求各记一条流水；动物/工厂状态按响应回写（幂等键 = 端点 + ts）",
        "注：排产受饲料厂空位 / 谷仓原料 / 解锁等级限制 —— 排不满会在上面的说明里写清楚",
    ]
    return preview


def _prepare_animal_harvest(action: dict, ctx: Context) -> Preview:
    """收货预演：选「有产物待收」的动物 → 按产物分桶 → 本地校验 → 逐条算请求。

    与喂养的区别只有两点：**不花资源**（没有饲料校验），但同样要守住
    「一条请求一个产物 ID」和「货仓放得下」（客户端 `doAnimalCollect` 有
    `barn_full`/`storage_full` 守卫，仓库满时它根本不发请求）。
    """
    params = dict(action.get("params") or {})
    yard_ids = tuple(str(x) for x in ([params.get("yard_id")] if params.get("yard_id") else []))
    animal_ids = tuple(str(x) for x in (params.get("animal_ids") or ()))
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：收货要能定位动物与产物，拒绝执行")
        return preview

    yards, animals = fa.animal_rows(ctx.store)
    preview.targets = []
    if not animals:
        preview.problems.append("当前快照里没有动物 —— 先点「⟳ 获取最新数据」或建栏买动物")
        return preview

    picked, notes = fa.pick_harvestable(animals, yard_ids=yard_ids, animal_ids=animal_ids,
                                        max_animals=fa.DEFAULT_MAX_HARVEST_ANIMALS)
    preview.notes = list(notes)
    if not picked:
        states: dict[str, int] = {}
        for animal in animals:
            state = fa.animal_state(animal)
            states[state] = states.get(state, 0) + 1
        detail = "／".join(f"{fa.STATE_LABELS.get(k, k)} {v}" for k, v in sorted(states.items()))
        preview.problems.append(f"没有「有产物待收」的动物：{detail or '快照里没有动物'} —— "
                                "生产中/空闲的都不收（收了也是空的）")
        return preview

    feed_plans, group_notes = fa.group_by_product(picked, max_batches=fa.DEFAULT_MAX_BATCHES)
    preview.notes += group_notes
    plans = [fa.HarvestPlan(product_id=p.product_id, animals_rows=p.animals_rows)
             for p in feed_plans]
    preview.targets = plans
    for plan in plans:
        preview.lines.append(plan.describe())
    preview.lines.append(f"数据来源：{ctx.origin}")

    total_problems: list[str] = []
    for plan in plans:
        total_problems += [f"[{plan.product_id}] {item}" for item in
                           fa.harvest_precheck(plan, animals=animals, yards=yards,
                                               store=ctx.store, base_ms=ctx.base_ms)]
    preview.problems += total_problems
    if total_problems:
        return preview

    try:
        for plan in plans:
            batch = fa.plan_harvest_batch(plan, token=ctx.token, fv=ctx.fv)
            fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(
                f"{plan.cfg.get('name') or plan.species_id} {plan.count} 只 "
                f"→ 收产物 {plan.product_id}", batch, ctx.token))
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview

    preview.expected = [
        f"{sum(p.count for p in plans)} 只动物 → 产物按响应 `msg 102 items_inc` 入仓",
        "动物回到**空闲**：last_feed_time=-1 / product_status=0"
        "（照抄客户端 replayAnimalHarvest，收完可以再喂）",
        "每只一条 animal_log（kind=harvest）+ 若干 mutation（改动可回溯）",
        "经验按响应 `msg 103 exp_inc` 记账",
    ]
    return preview


# ============================================================================
# 四·五、订单：提交 / 等完成 / 领奖 / 删除（订单板页上的按钮全走这里）
# ============================================================================

def order_list(ctx: Context) -> list:
    """当前订单板的订单（`ol.Order`，按槽位排序）。

    板子空 / 快照更新时先按当前快照的 msg 15 对齐一次（**不发包** ——
    panorama 本来就带订单板，看订单不该额外发一次 order/query）。
    """
    if ctx.store is None:
        return []
    ol.ensure_board(ctx.store)
    return [ol.Order.from_row(row) for row in ctx.store.order_board()]


def snapshot_age_ms(store) -> int | None:
    """当前快照「多久以前采的」→ 毫秒；读不到就 `None`（当作不知道，不拦）。

    补货 / 种地必须看这个：地块是**快照**里的信息，几分钟前的空地在服务端可能已经种上了，
    照着旧库种下去只会换回一个 `20006 农场状态错误`（2026-10-18 实测 6 条 plant 全被拒）。
    """
    return sp.snapshot_age_ms(store)          # 单一实现：口径在 store_policy 里定义一次


def _policy_row_item(row: dict) -> int:
    """逐项监控行 → 道具 ID（`policy-<item_id>` 那种行；其它行给 0）。"""
    key = str(row.get("key") or "")
    if not key.startswith("policy-"):
        return 0
    try:
        return int(key.split("-", 1)[1])
    except (IndexError, ValueError):
        return 0


def _monitor_sort_key(item_id: int) -> tuple:
    """逐项监控的统一行序键：**工厂建筑 id → 解锁等级 → 道具 ID**。

    2026-10-31 用户口径：「货仓 逐项库存监控 · 工厂产品（货仓）+ 其它（125 行）
    这部分的产品按照工厂来源排序，现在太乱了」—— 一级键是产出它的**建筑 id**，
    于是同一座厂的产物连在一起（105003 糕点铺的 6 种、105008 乳品厂的 3 种…），
    厂与厂之间按 id 升序，最后才是「配置表查不到产线」的杂物（建筑 id = 0 的反面：
    它们也走 0，但因为分区不同会单独成段，排在工厂段之后）。

    ⚠ 三个键全部来自配置表，**与库存 / 开关 / 等级变化无关**：
    `_patch` 只有「行序完全一致」时才只改字，顺序一变就整块重建（125 行 ≈ 半秒）。
    """
    building_id, _name = sp.maker_building(item_id)
    return (int(building_id or 0), int(sp.unlock_level(item_id) or 0), int(item_id))


def monitor_rows(ctx: Context, *, max_rows: int | None = None
                 ) -> tuple[list[dict], dict[str, list[dict]]]:
    """逐物品监控 → `(一键行, {分区: 行列表})`。

    2026-10-29 用户给了分类表，并要求「**不要放在同一处**」：全部 200 行堆在谷仓页
    既滚不动、也分不清该去哪个页面看。现在**按「谁产」分区**，一个物品只出现在一页：

    | 页面 | 分区 | 物品（对应用户的分类表） |
    |---|---|---|
    | 谷仓 | `crops` | 201001~201015 种植·农田作物 |
    | 果园花圃 | `orchard` / `apiary` | 205001~ 果树花丛产物 / 211001 蜂糖 |
    | 养殖 | `animals` | 203001~ 饲料 + 202001~ 养殖产物 |
    | 货仓 | `factory` / `other` | 204xxx / 208xxx / 209xxx / 210xxx + 查不到产线的杂物 |
    | 鱼饵垂钓 | `fishery` | 206001~3 / 207001~3（`fishery_rows`，不在这里） |

    分区口径只有 `store_policy.monitor_group` 一处（按 `item_graph` 的产线种类算，
    不写死 id 段）；这里只负责「**一次遍历**、算一次来源、按分区装桶」——
    分成 5 次各扫 200 行的话，一次 `build_pages` 会多烧 100ms。

    每行四件套不变：**下限 / 上限 / 自动生产 / 自动出售**，改完自动保存
    （`autosave_action` → `warehouse.policy.save`），另有一个「移出监控」按钮。
    """
    if ctx.store is None:
        return [], {}
    stock_now = sp.stock(ctx.store)
    by_cat = sp.stock_by_category(ctx.store)
    caps = sp.capacity(ctx.store)
    usage = sp.usage(ctx.store)
    facts = sp.policies(ctx.store)
    tasks, _plan_notes = sp.plan_fill(ctx.store)
    sales, _sale_notes = sp.plan_sales(ctx.store)
    level = ctx.level

    # 补货不看逐物品下限了（「能生产就生产」），这里只留出售那边的超限件数
    highs = sum(1 for p in facts.values() if p.auto_sell and stock_now.get(p.item_id, 0) > p.max_count)
    usage_text = " ｜ ".join(
        f"{sp.CATEGORY_LABELS[cat]} {usage.get(cat, {}).get('used', 0)}/{caps.get(cat, '—')}"
        for cat in (1, 2))
    bulk = [{
        "key": "warehouse-policy-bulk", "tone": "ok" if (tasks or sales) else "info",
        "caption": "仓库 · 能生产就生产 / 出售",
        "hint": f"{usage_text} ｜ 高于上限 {highs} 件"
                f" ｜ 本轮能排 {len(tasks)} 项、可卖 {len(sales)} 项",
        "inputs": [],
        "buttons": [
            _btn("能生产就生产", "warehouse.restock", {}, tone="primary", enabled=bool(tasks),
                 tip="不看逐物品上下限：工厂有空位、原料够就排，按耗时最短优先；"
                     "原料不够时补种对应作物，单轮任务数有上限"),
            _btn("按策略出售超上限", "warehouse.sell", {}, tone="plain", enabled=bool(sales),
                 tip="高于上限且开了自动出售的物品卖掉（market/sale），只卖到上限"),
            _btn("全部存成策略行", "warehouse.seed", {}, tone="plain",
                 tip="清单里每件物品本来都有一行可改；这个按钮只是把「已解锁 / 有货 / 订单要的」"
                     "那些一次性写成 0~0 的策略行，省得逐件保存"),
        ],
    }]

    # 清单：两个仓库里**本页负责的那几段**（配置表全集，含 0 库存 / 未解锁）——
    # 被「移出监控」的才不在清单里，它们只出现在该分区顶部那个「加回监控」下拉里。
    hidden = sp.hidden_items(ctx.store)
    monitored: dict[int, list[int]] = {1: [], 2: []}
    seen_items: set[int] = set()
    for category in (1, 2):
        bucket = monitored[category]
        # 三种来源取并集：① 配置表全集（含未解锁，这样还没解锁的道具也能先设上下限）
        # ② 现在有库存的 ③ 已经有策略行的（活动道具 / 配置表里没有的老道具不会漏）
        pool: list[int] = list(sp.catalog_items(category))
        pool += [i for i, count in (by_cat.get(category) or {}).items() if count > 0]
        pool += [i for i, policy in facts.items() if policy.category == category]
        for item_id in pool:
            if item_id in hidden or item_id in seen_items:
                continue
            # 鱼饵 / 海鲜由「鱼饵垂钓」页专管（`fishery_rows`）：不在这里出第二份。
            if sp.monitor_group(item_id) == "fishery":
                continue
            seen_items.add(item_id)
            bucket.append(item_id)
    # ⚠ 排序**必须与数据无关**：`_patch` 只有「行序完全一致」时才只改字，
    # 顺序一变就整块重建（200 行 ≈ 1 秒）。所以键只用「配置表里写死的」东西。
    # 2026-10-31 用户口径：「货仓 逐项库存监控 · 工厂产品（货仓）+ 其它（125 行）
    # 这部分的产品按照工厂来源排序，现在太乱了」—— 一级键换成**工厂建筑 id**：
    # 同一座厂的产物连在一起，厂与厂之间按 105003 糕点铺 → 105032 冰沙甜品店升序。
    # 非工厂品建筑 id = 0，退化成原来的「解锁等级 → 道具 ID」—— 谷仓 / 果园 / 养殖
    # 三页的行序因此一字不动（那几段全是 crop/tree/animal，建筑 id 都是 0）。
    for category in (1, 2):
        monitored[category].sort(key=_monitor_sort_key)
    known = set(monitored[1]) | set(monitored[2])
    pending_qty = sp.pending(ctx.store)
    buckets: dict[str, list[dict]] = {key: [] for key in sp.MONITOR_GROUPS}
    cap_rows = int(max_rows) if max_rows and int(max_rows) > 0 else None
    for category in (1, 2):
        items = monitored[category] if cap_rows is None else monitored[category][:cap_rows]
        for item_id in items:
            group = sp.monitor_group(item_id)
            policy = facts.get(item_id) or sp.policy_of(ctx.store, item_id, category=category)
            count = int(stock_now.get(item_id, 0))
            cap = caps.get(category)
            inflight = int(pending_qty.get(item_id, 0))
            unlock = sp.unlock_level(item_id)
            # 「未解锁」要写在行上：0 库存 + 一排开关，不解释一句会让人以为坏了
            locked = bool(level is not None and unlock and int(unlock) > int(level))
            flag = ""
            # ⚠ 「来源」必须写在行上：鸡蛋/牛奶以前和面包一样只显示「货仓 ｜ 牛奶」，
            # 用户看到一排「生产」开关，以为该由补货/工厂去补（2026-10-18 反馈：
            # 「鸡蛋，牛奶等补货是在养殖部分，注意区分来源，农作物是种植」）。
            # 来源口径统一走 `sp.item_source`，与排产分派同一套判据。
            source, detail = sp.item_source(item_id)
            # 三量口径：待补货 = 现有 + 在产 仍低于下限（在产能补上的不标，免得以为还要排产）
            if policy.auto_produce and count + inflight < policy.min_count:
                short = policy.min_count - count - inflight
                # 养殖产物不会「被补货补出来」：只报差多少，来源那句已经在前面写了
                # 养殖 / 果园产物都「补货补不出来」：只报差多少，
                # 别写「待补货」让人以为点开关就能补齐
                flag = (f" ｜ 还差 {short}"
                        if source in (sp.SOURCE_ANIMAL, sp.SOURCE_TREE)
                        else f" ｜ 待补货（还差 {short}）")
            if policy.auto_sell and policy.max_count and count > policy.max_count:
                flag = " ｜ 待出售"
            if source == sp.SOURCE_ANIMAL:
                src_tag = f" · 养殖（{detail}产出）"
                src_hint = f" ｜ 等{detail}产出，养殖通道收"
                produce_tip = (f"{detail}的产物：这个开关**不负责**把它变出来 —— "
                               "动物到点由养殖通道收进仓库；这里只管上下限与出售")
            elif source == sp.SOURCE_TREE:
                # 苹果 205001 … 芒果 205008：**果树 / 花丛产物**（进谷仓，但产地是果园）
                src_tag = f" · 果园（{detail}产出）"
                src_hint = f" ｜ 等{detail}出产，果园花圃收（不是种地）"
                produce_tip = (f"{detail}的产物：这个开关**不负责**把它变出来 —— "
                               "去「果园花圃」逐棵收获，或一键「收全部可收」；"
                               "这里只管上下限与出售")
            elif source == sp.SOURCE_CROP:
                src_tag = " · 种植"
                src_hint = " ｜ 自己种地，成熟后农田通道收"
                produce_tip = "低于下限时自动补到上限（种地，占空地）"
            elif source == sp.SOURCE_FACTORY:
                src_tag = f" · 工厂（{detail}）"
                src_hint = f" ｜ 在「{detail}」排产"
                produce_tip = f"低于下限时自动补到上限（在「{detail}」排产，耗原料）"
            else:
                src_tag = " · 来源未知"
                src_hint = " ｜ 配置表里没有可生产的配方"
                produce_tip = "低于下限时自动补到上限（但配置表里找不到能生产它的地方）"
            buckets[group].append({
                "key": f"policy-{item_id}", "tone": "ok" if flag else "idle",
                "caption": f"{sp.KIND_LABELS[sp.KIND_OF_CATEGORY[category]]} ｜ "
                           f"{sp.label_of(item_id)}{src_tag}",
                "hint": f"现有 {count}" + (f"/{cap}" if cap else "") + f" ｜ {policy.min_count}~{policy.max_count}"
                        + (f" ｜ 在产 {inflight}" if inflight else "")
                        + (" ｜ 无策略" if not policy.configured else "")
                        + (f" ｜ ※未解锁(Lv{int(unlock)})" if locked else "")
                        + src_hint
                        + flag,
                "inputs": [
                    {"id": "min_count", "label": "下限", "kind": "spin", "minimum": 0,
                     "maximum": 999, "step": 1, "width": 70, "value": str(policy.min_count)},
                    {"id": "max_count", "label": "上限", "kind": "spin", "minimum": 0,
                     "maximum": 999, "step": 1, "width": 70, "value": str(policy.max_count)},
                    {"id": "auto_produce", "label": "生产", "kind": "select", "width": 70,
                     "options": [{"value": "0", "label": "关"}, {"value": "1", "label": "开"}],
                     "value": "1" if policy.auto_produce else "0",
                     "tip": produce_tip},
                    {"id": "auto_sell", "label": "出售", "kind": "select", "width": 70,
                     "options": [{"value": "0", "label": "关"}, {"value": "1", "label": "开"}],
                     "value": "1" if policy.auto_sell else "0",
                     "tip": "高于上限的部分自动卖掉"},
                ],
                # 改完不用再点「保存」：控件一变（停下 0.6 秒）就自动落库，见
                # `welove520._make_actions` 的 `autosave_action`（结构与按钮 spec 一致）。
                "autosave_action": {"label": "自动保存",
                                    "action": {"id": "warehouse.policy.save",
                                               "params": {"item_id": str(item_id)}}},
                "buttons": [_btn("移出监控", "warehouse.policy.drop", {"item_id": str(item_id)},
                                 tone="plain",
                                 tip="不再监控这件物品：删掉策略行、并记进「已移出」名单；"
                                     "库存本身不受影响，想反悔用顶上「加回监控」加回来")],
            })
    # 桶内再统一排一次：上面是「谷仓 → 货仓」两个 category 分头 append 的，
    # 万一某件东西跨了仓（category 1 里也有工厂品），同一分区的行会被拆成两截。
    # 用同一个键重排，行序就只跟配置表有关（热更新仍只改字，不重建）。
    for bucket_rows in buckets.values():
        bucket_rows.sort(key=lambda row: _monitor_sort_key(_policy_row_item(row)))
    def _rank(item_id: int) -> tuple:
        """下拉排序：有库存的多 → 已解锁的先 → 按解锁等级 → 按名字。

        这个下拉现在**只剩「被移出监控的」**（清单默认已是全集），所以顺序只影响
        一次多件移出时谁排前面 —— 有货的先冒出来，加回去的优先级最高。
        """
        unlock = sp.unlock_level(item_id) or 0
        return (-int(stock_now.get(item_id, 0)),
                bool(level is not None and unlock > int(level)), unlock, sp.label_of(item_id))

    # 「加回监控」**按分区各一条**：移到谷仓页的只加回作物、移到养殖页的只加回饲料/产物…
    # 用一份全局下拉会让「在养殖页把小麦加回来」这种事发生，加回来之后还不在本页显示（更迷惑）。
    for group in sp.MONITOR_GROUPS:
        extra = [item_id for item_id in sp.monitor_candidates(ctx.store)
                 if item_id not in known and sp.monitor_group(item_id) == group]
        if not extra:
            continue
        extra.sort(key=_rank)
        back = sum(1 for item_id in extra if item_id in hidden)
        locked = sum(1 for item_id in extra
                     if level is not None and (sp.unlock_level(item_id) or 0) > int(level))
        empty = sum(1 for item_id in extra if int(stock_now.get(item_id, 0)) <= 0)
        tags = [f"已移出监控 {len(extra)} 件"]
        if empty:
            tags.append(f"其中 0 库存 {empty} 件")
        if locked:
            tags.append(f"未解锁 {locked} 件")
        buckets[group].insert(0, {      # 插到最前面：行多时底部没人滚到
            "key": "policy-add", "tone": "ok" if back else "info",
            "caption": "加回监控（" + " · ".join(tags) + "）",
            "hint": f"这一段（{sp.MONITOR_GROUPS[group]}）里被你「移出监控」的那些："
                    "选中后点「加回」即可恢复成 0~0 的策略行"
                    "（顺序按有货优先，标签带 ※未解锁(LvN) 的是等级还没到）",
            "inputs": [{"id": "item_id", "label": "物品", "kind": "select",
                        "options": [{"value": str(i),
                                     "label": sp.label_of(i) + sp.candidate_hint(
                                         i, stock_now, level=level)}
                                    for i in extra],
                        "value": str(extra[0]),
                        "tip": f"共 {len(extra)} 件（都是这一段里你移出的）：有库存的排在前面"}],
            "buttons": [_btn("加回监控", "warehouse.policy.save", {}, tone="plain",
                             tip="恢复成 0~0、自动关的策略行，再逐项设置")],
        })
    return bulk, buckets


def warehouse_rows(ctx: Context, *, max_rows: int | None = None,
                   scopes: tuple[str, ...] | None = None) -> tuple[list[dict], list[dict]]:
    """旧签名兼容：`(一键行, 行列表)` —— 默认把**所有分区**按固定顺序拼成一份。

    新代码请直接用 `monitor_rows()`（按页面取分区）；这个包装留给自检与 CLI，
    免得它们为了「一次看全」写五遍。
    """
    bulk, buckets = monitor_rows(ctx, max_rows=max_rows)
    order = tuple(scopes) if scopes else tuple(sp.MONITOR_GROUPS)
    merged: list[dict] = []
    for key in order:
        merged += list(buckets.get(key) or [])
    return bulk, merged


def fishery_rows(ctx: Context) -> list[dict]:
    """「鱼饵垂钓」页的逐项监控行 —— 3 种诱饵 + 3 种海鲜，**只读库、0 发包**。

    2026-10-29 用户要求：这 6 件的库存监控**只在这个页面显示**，从谷仓页移除
    （`warehouse_rows` 里已经把它们剔掉，见 `farm_fishery.ALL_ITEMS`）。

    每行四件套和仓库页同款（下限 / 上限 / 自动），`autosave_action` 也是同一个
    `warehouse.policy.save` —— 上下限只有一个存放处（`item_policy`），不另造一份；
    差别只在**「自动」的含义**：诱饵 = 低于下限在鱼饵厂排产；海鲜 = 低于下限就垂钓。
    """
    if ctx.store is None:
        return []
    snap = _fishery_snapshot(ctx)
    stock_now = snap["stock"]
    st = snap["state"]
    house = snap["bait_factory"]
    bait_id = house.id if house is not None else None
    inflight_seafood: dict[int, int] = {}
    if snap["fishery"] is not None:
        for product in snap["fishery"].growing or []:
            key = sp.num(product.get("item_id"))
            if key is not None:
                inflight_seafood[int(key)] = inflight_seafood.get(int(key), 0) + 1
    inflight_bait: dict[int, int] = {}
    if house is not None:
        for product in house.growing or []:
            key = sp.num(product.get("item_id"))
            if key is not None:
                inflight_bait[int(key)] = inflight_bait.get(int(key), 0) + 1

    rows: list[dict] = []
    for item_id in ffi.BAITS + ffi.SEAFOODS:
        policy = snap["policies"].get(item_id) or sp.policy_of(ctx.store, item_id)
        count = int(stock_now.get(item_id, 0))
        is_bait = item_id in ffi.BAITS
        inflight = (inflight_bait if is_bait else inflight_seafood).get(item_id, 0)
        partner = ffi.seafood_of(item_id) if is_bait else ffi.bait_of(item_id)
        counter = stock_now.get(partner, 0) if partner else 0
        tag = "诱饵" if is_bait else "海鲜"
        flag = ""
        if policy.auto_produce and count + inflight < policy.min_count:
            flag = f" ｜ 低于下限（还差 {policy.min_count - count - inflight}）"
        seconds = ffi.produce_seconds(item_id)
        if is_bait:
            where = (f"在鱼饵厂排产（{ffi.fmt_duration((seconds or 0) * 1000)}一锅）"
                     if house is not None else "快照里没有鱼饵工厂 —— 排不了")
            watch = f" ｜ 配对 {ffi.item_name(partner) or partner}"
        else:
            if not st.get("known"):
                where = "周期未知（先刷新一次读到 msg_type=104）"
            elif st["can_fish"]:
                where = (f"现在可钓（本周期已钓 {st['fish_count']}/{ffi.FISH_PER_CYCLE}，"
                         f"剩 {ffi.fishes_left(st)} 次）")
            else:
                where = (f"周期冷却中，{ffi.fmt_duration(st['left_ms'])}后到下一周期"
                         + (f"（{ffi.fmt_clock(st['next_cycle_ms'])}）"
                            if st.get("next_cycle_ms") else ""))
            bait_name = ffi.item_name(partner) or str(partner)
            watch = f" ｜ 诱饵 {bait_name} {counter}"
            if counter <= 0:
                watch += "（没有诱饵就先排产）"
        buttons: list[dict] = []
        if is_bait and bait_id is not None:
            buttons.append(_btn("排产一锅", "factory.produce",
                                {"factory_id": bait_id, "item_id": item_id}, tone="plain",
                                tip="在鱼饵厂排一锅（`factory/produce`）：受槽位与原料限制，"
                                    "原料不够会被本地拦住"))
        if not is_bait:
            buttons.append(_btn("钓一次", "farm.fishery.fish", {"seafood_id": item_id},
                                tone="primary",
                                tip="`fishery/fish`（一次耗 1 份诱饵、10 秒完工）；"
                                    "周期没到 / 已钓满 2 次 / 槽位被占 / 诱饵不足 → 本地拦下"))
        rows.append({
            "key": f"fishery-{item_id}", "tone": "ok" if flag else "idle",
            "caption": f"{tag} ｜ {ffi.item_label(item_id)}",
            "hint": f"现有 {count}" + (f" ｜ 在产 {inflight}" if inflight else "")
                    + f" ｜ {policy.min_count}~{policy.max_count or '不限'}"
                    + watch + " ｜ " + where + flag
                    + (" ※未解锁" if (ctx.level and (sp.unlock_level(item_id) or 0) > ctx.level)
                       else ""),
            "inputs": [
                {"id": "min_count", "label": "下限", "kind": "spin", "minimum": 0,
                 "maximum": 999, "step": 1, "width": 70, "value": str(policy.min_count)},
                {"id": "max_count", "label": "上限", "kind": "spin", "minimum": 0,
                 "maximum": 999, "step": 1, "width": 70, "value": str(policy.max_count)},
                {"id": "auto_produce", "label": "自动", "kind": "select", "width": 70,
                 "options": [{"value": "0", "label": "关"}, {"value": "1", "label": "开"}],
                 "value": "1" if policy.auto_produce else "0",
                 "tip": ("低于下限就在鱼饵厂排产，补到上限" if is_bait
                         else "低于下限就垂钓，补到上限（受周期次数与诱饵限制）")},
            ],
            "autosave_action": {"label": "自动保存",
                                "action": {"id": "warehouse.policy.save",
                                           "params": {"item_id": str(item_id)}}},
            "buttons": buttons,
        })
    return rows


def order_rows(ctx: Context, *, max_rows: int = 20) -> tuple[list[dict], list[dict], list[dict]]:
    """订单页的操作行 → `(一键行, 逐单行)`。

    逐单行的按钮按「这单现在该干什么」给：

    * `status=1`（已完成）→ 「领取奖励」；
    * 货齐且不在倒计时 → 「提交这单」；
    * 缺货 / 倒计时 / 已提交等完成 → 提交按钮**置灰**并在 tip 里说清原因；
    * 没完成的单都给「删除订单」（已完成的**不给** —— 该领奖，删了白干）。
    """
    orders = order_list(ctx)
    stock = ol.stock_map(ctx.store) if ctx.store is not None else {}
    # 在产（份）：只进「缺货」的提示文案（现有 + 在产 还差多少），不改变「能不能交」的判定
    inflight_map = sp.pending(ctx.store) if ctx.store is not None else {}
    pending = [o for o in orders if not o.finished]
    # 展示用：算「一共有几单能交」；真正执行时一轮最多 `DEFAULT_MAX_ORDERS` 单
    picks, _plan_notes = ol.plan_submit(pending, stock, max_orders=99)
    finished = [o for o in orders if o.finished]

    if orders:
        hint = (f"待领奖 {len(finished)} ｜ 可提交 {len(picks)}"
                f"（按每份货收益排队）"
                + (f" ｜ 缺货/倒计时 {len(pending) - len(picks)}" if len(pending) > len(picks) else ""))
    else:
        hint = "订单板是空的：点「取最新订单」发一次只读的 order/query"

    # 自动规则：这轮会删几单（只读判定，不发包）
    rules_map = sp.rules(ctx.store) if ctx.store is not None else {"blacklist": [],
                                                                   "max_hours": 0,
                                                                   "delete_zero": True}
    verdicts: dict[int, dict] = {}
    if ctx.store is not None:
        policies_map = sp.policies(ctx.store)
        factories = sp.factory_list(ctx.store)
        fields = [int(row["id"]) for row in sp.free_fields(ctx.store)]
        pending_map = sp.pending(ctx.store, factories=factories)   # 在产（份）：删单判定要扣
        for order in pending:
            verdicts[order.order_id] = sp.judge_order(
                order, stock_now=stock, policies_map=policies_map, factories=factories,
                fields=fields, rules_map=rules_map, pending_now=pending_map,
                field_total=sp.field_total(ctx.store))
    delete_count = sum(1 for v in verdicts.values() if v["delete"])
    rule_hint = (f"自动规则：名单 {len(rules_map['blacklist'])} 件 ｜ "
                 f"上限 {rules_map['max_hours']:g} 小时 ｜ 本轮拟删 {delete_count} 单")
    # 每日奖励（10 / 20 单档）：状态从 meta 的 `orders.daily` 读（msg 226 落的），
    # 没取过订单板就没有数字 —— 不猜「0 单」，直接说「还没取过」。
    daily = ol.daily_of(ctx.store) if ctx.store is not None else {}
    daily_count = daily.get("order_count")
    daily_boxes = daily.get("boxes") or []
    boxes_ready = ol.ready_boxes(daily_boxes, daily_count)
    daily_text = (ol.boxes_text(daily_boxes, daily_count)
                  if (daily_count is not None or daily_boxes) else
                  "每日奖励：还没取过订单板（点「取最新订单」读一次）")
    bulk = [{
        "key": "bulk-order-run", "tone": "ok" if (finished or picks or delete_count or boxes_ready)
                                       else "idle",
        "caption": "订单 · 自动跑一轮（删单 + 补货 + 逐单提交，最多 3 单）",
        "hint": hint + " ｜ " + rule_hint + " ｜ " + daily_text,
        "inputs": [],
        "buttons": [
            _btn("自动跑一轮", "order.auto", {}, tone="primary",
                 enabled=bool(finished or picks or delete_count or boxes_ready),
                 tip="取单 → 领奖 → 按规则删单 → 缺货自动生产 → "
                     f"**一轮最多交 {ol.DEFAULT_MAX_ORDERS} 单** → 等几秒领奖 → "
                     "最后顺带领掉订单板每日奖励（够 10 / 20 单才发）。"
                     f"单与单之间隔 {ol.DEFAULT_DELAY:g} 秒、带随机抖动，避免连续刷单"),
            _btn(("领每日奖励" + (f"（{len(boxes_ready)} 档）" if boxes_ready else "")),
                 "order.box", {}, tone="primary", enabled=bool(boxes_ready),
                 tip="订单板每日奖励：当日完成 10 单 / 20 单各一个宝箱。\n"
                     "只领服务端标成「可领取」（`getStatus=1`）的档位 —— 已领过的不会再发。\n"
                     "body 只有 `box_index=10|20`，一条失败就停。"),
            _btn("只提交一单", "order.run", {}, tone="plain", enabled=bool(picks),
                 tip="不删单、不补货，只把库存够的**最优一单**交掉（手动单发，不批量）"),
            _btn("按规则删单", "order.cleanup", {}, tone="warn", enabled=bool(delete_count),
                 tip=f"只按三条规则删掉没救的单（本轮拟删 {delete_count} 张），"
                     "**不提交、不补货**；待领奖的会先领掉"),
            _btn("取最新订单", "order.refresh", {}, tone="plain",
                 tip="只读：发一次 order/query（两次之间至少隔 3 秒）。"
                     "响应里的 msg 226 会带回当日完成单数与两档每日奖励状态"),
        ],
    }]

    rows_out: list[dict] = []
    tone_of = {"reward": "ok", "submit": "info", "short": "warn",
               "waiting": "warn", "submitted": "warn"}
    for order in orders[:max_rows]:
        code, why = ol.check_order(order, stock, pending=inflight_map)
        buttons: list[dict] = []
        if code == "reward":
            buttons.append(_btn("领取奖励", "order.reward", {"order_id": str(order.order_id)},
                                tone="primary",
                                tip=f"金币 +{order.coin}、经验 +{order.exp}（以响应 msg 103 为准）"))
        else:
            buttons.append(_btn("提交这单", "order.submit", {"order_id": str(order.order_id)},
                                tone="primary" if code == "submit" else "plain",
                                enabled=(code == "submit"), tip=why))
        if not order.finished:
            buttons.append(_btn("删除订单", "order.refuse", {"order_id": str(order.order_id)},
                                tone="danger",
                                tip="order/refuse：服务端会把这个槽位换成一张新单"
                                    "（换来的新单可能带倒计时）"))
        # 行内文字要**短**：这一行是「说明 + 按钮」横排，长句会把按钮挤出屏幕
        # （按钮区在右侧、不换行）。长解释放按钮 tip 里。
        if code == "reward":
            short = "已完成 · 可领奖"
        elif code == "submit":
            short = "货齐 · 可提交"
        elif code == "waiting":
            short = f"倒计时 {ol.human_ms(order.time_left * 1000)}"
        elif code == "submitted":
            short = "已提交 · 等完成"
        else:
            short = "缺 " + "、".join(f"{ol.name_of(gap['item_id']) or gap['item_id']}×{gap['short']}"
                                     for gap in shortage_gaps(order, stock))
        # 需求只列前两项（按钮在右侧、不换行；全文进「提交」按钮的 tip）。
        # 2026-10-31 用户口径：**写物品名称**，不要 `204043×1` 这种裸 ID。
        needs = [f"{ol.name_of(item['item_id']) or item['item_id']}×{item['count']}"
                 for item in order.items]
        need_text = " + ".join(needs[:2]) + (" …" if len(needs) > 2 else "")
        buttons[-1 if order.finished else 0]["tip"] += f" ｜ 这单要：{order.demand_text()}"
        verdict = verdicts.get(order.order_id) or {}
        auto_note = ""
        if verdict.get("delete"):
            auto_note = " ｜ ⚠ 自动删：" + str((verdict.get("reasons") or [""])[0])[:28]
        elif verdict.get("hours"):
            auto_note = f" ｜ 预计 {float(verdict['hours']):.1f} 小时"
        rows_out.append({
            "key": f"order-{order.order_id}",
            "tone": tone_of.get(code, "idle"),
            "caption": f"槽 {order.slot} · {order.order_id} ｜ "
                       f"{order.coin} 金币 / {order.exp} 经验",
            "hint": f"{short} ｜ 需求 {need_text}{auto_note}",
            "inputs": [],
            "buttons": buttons,
        })
    # 2026-10-31 用户口径：删掉「本轮排单说明」行 —— 逐单行里已经写着「缺 / 可提交 / 自动删」，
    # 再说一遍排单顺序只是噪音（那一行没有按钮，却照样参与宽度，把上面的按钮往左挤）。

    # ---- 自动删除规则（放订单页顶部，跟订单一起看）----
    blacklist = list(rules_map.get("blacklist") or [])
    # 名单下拉只放「眼下用得上」的：订单正在要的 + 仓库里有货的（配置表全量 150+ 件，翻不动）
    option_ids = sorted({int(item["item_id"]) for order in orders for item in order.items}
                        | {key for key, value in stock.items() if value})
    if not option_ids and ctx.store is not None:
        option_ids = sp.seed_candidates(ctx.store)
    item_options = [{"value": str(item_id), "label": sp.label_of(item_id)}
                    for item_id in option_ids]
    rule_rows: list[dict] = [{
        "key": "order-rule-hours", "tone": "info",
        "caption": "自动删除：预计生产超过 n 小时就删单",
        "hint": f"当前 n = {rules_map['max_hours']:g} 小时（0.5~24，按 0.5 步进）"
                + (" ｜ 零库存规则：开" if rules_map.get("delete_zero") else " ｜ 零库存规则：关"),
        "inputs": [{"id": "hours", "label": "小时", "kind": "spin",
                    "minimum": sp.MIN_MAX_HOURS, "maximum": sp.MAX_MAX_HOURS,
                    "step": sp.HOURS_STEP, "decimals": 1,
                    "value": f"{rules_map['max_hours']:g}",
                    "tip": "按配置表估算：作物看生长时间，工厂货看生产时间 + 原料生产时间"}],
        "buttons": [_btn("保存", "order.rule.save", {}, tone="primary",
                         tip="只改本地规则，不发包；下一轮自动跑单时生效")],
    }, {
        "key": "order-rule-blacklist-add", "tone": "warn",
        "caption": f"删单名单（{len(blacklist)} 件）",
        "hint": ("、".join(sp.label_of(x) for x in blacklist[:6])
                 + (" …" if len(blacklist) > 6 else "")) if blacklist else "名单为空",
        "inputs": [{"id": "item_id", "label": "物品", "kind": "select",
                    "options": item_options,
                    "value": str(item_options[0]["value"]) if item_options else ""}],
        "buttons": [_btn("加入名单", "order.blacklist.add", {}, tone="danger",
                         tip="订单需求里只要含这件物品，整单直接删除（不发那单）")],
    }]
    for item_id in blacklist:
        rule_rows.append({
            "key": f"order-rule-black-{item_id}", "tone": "warn",
            "caption": f"名单：{sp.label_of(item_id)}（{item_id}）",
            "hint": "命中即删单",
            "inputs": [],
            "buttons": [_btn("移出名单", "order.blacklist.remove", {"item_id": item_id},
                             tone="plain", tip="移出后这单会重新参与提交与自动生产")],
        })
    return bulk, rows_out, rule_rows


#: 车厢状态（客户端 `TRAIN_BOX_STATUS` 同值）：0 未装箱 / 1 已装箱 / 2 可领奖。
TRAIN_BOX_LABELS = {0: "未装箱", 1: "已装箱", 2: "可领奖"}
#: 列车状态（客户端 `TRAIN_STATUS` 同值）：0 未装满 / 1 已发车 / 2 等待取货。
TRAIN_STATUS_LABELS = {0: "未装满", 1: "已发车", 2: "等待取货"}


def _train_snapshot(ctx: Context | None) -> dict:
    """火车只读底子：库里的 `farm_train` / `farm_train_box` + 库存 + 自己的 farm_id。

    **零发包** —— 读的是当前快照写进库的那两张表（与页面同一份数据），
    所以「页面上写着未装箱」和「这一行给装货按钮」不会打架。
    """
    store = getattr(ctx, "store", None) if ctx is not None else None
    if store is None:
        return {"trains": [], "stock": {}, "farm_id": "", "store": None}
    trains: dict[int, dict] = {}
    for row in store.table_rows("farm_train"):
        train_id = int(row.get("train_item_id") or 0)
        trains[train_id] = {
            "train_item_id": train_id,
            "train_status": int(row.get("train_status") or 0),
            "is_unlock": int(row.get("is_unlock") or 0),
            "unlock_level": int(row.get("unlock_level") or 0),
            "box_count": int(row.get("box_count") or 0),
            "boxes": [],
        }
    for row in store.table_rows("farm_train_box"):
        train = trains.get(int(row.get("train_item_id") or 0))
        if train is None:
            continue
        train["boxes"].append({
            "slot": int(row.get("slot") or 0),
            "item_id": int(row.get("item_id") or 0),
            "count": int(row.get("count") or 0),
            "box_status": int(row.get("box_status") or 0),
            "coin": int(row.get("coin") or 0),
            "exp": int(row.get("exp") or 0),
        })
    for train in trains.values():
        train["boxes"].sort(key=lambda box: box["slot"])
    return {
        "trains": [trains[key] for key in sorted(trains)],
        "stock": ol.stock_map(store),
        "farm_id": fte.farm_id_of(store),
        "store": store,
    }


def _train_box_row(train: dict, box: dict, stock: dict[int, int]) -> dict:
    """一节车厢一行：状态 ｜ 要什么（物品名×数量）｜ 库存 / 还差 ｜ 装货 或 领取奖励。"""
    status = int(box.get("box_status") or 0)
    need = int(box.get("count") or 0)
    have = int(stock.get(box.get("item_id")) or 0)
    short = max(0, need - have)
    name = ftr.item_name(box.get("item_id"))
    train_id = int(train.get("train_item_id") or 0)
    unlocked = bool(train.get("is_unlock"))
    train_status = int(train.get("train_status") or 0)
    bits: list[str] = []
    if status == 0:
        bits.append(f"库存 {have}")
        bits.append(f"还差 {short}" if short else "库存够")
    elif status == 2:
        bits.append("可领奖（在车上等着领）")
    else:
        bits.append("在车上（已装好，到站后可领）")
    bits.append(f"+{box.get('coin') or 0} 金币 / +{box.get('exp') or 0} 经验")
    buttons: list[dict] = []
    if status == 2:
        buttons.append(_btn(
            "领取奖励", "farm.train.collect",
            {"train_item_id": str(train_id), "slot": str(box.get("slot"))},
            tone="primary",
            tip=f"`train/collect`：`slots={train_id}:{box.get('slot')}`（客户端 "
                f"`sendCollectPrizeRequest` 就是这么拼的）—— 只领这一节，一条写请求。"
                f"领完服务端会立刻给这节换一份新需求"))
    elif status == 0:
        why: list[str] = []
        if not unlocked:
            why.append(f"列车还没解锁（Lv{train.get('unlock_level')}）")
        if train_status != 0:
            why.append(f"列车{TRAIN_STATUS_LABELS.get(train_status, train_status)}，装了也没用")
        if short:
            why.append(f"库存 {have}/{need}，还差 {short} 件 —— 缺货不发（服务端会回 20121）")
        enabled = not why
        buttons.append(_btn(
            "装货", "farm.train.load",
            {"train_item_id": str(train_id), "slot": str(box.get("slot"))},
            tone="primary" if enabled else "plain", enabled=enabled,
            tip=("；".join(why) if why else
                 f"`train/containerize`：只装这一节（`rainbow_coin=0`，绝不花彩虹币补）")))
    caption = (f"车厢 {box.get('slot')} ｜ {TRAIN_BOX_LABELS.get(status, status)}"
               f" ｜ {name}×{need}")
    tone = ("ok" if status == 2 else
            ("idle" if status == 1 else ("warn" if short else "info")))
    return {
        "key": f"train-{train_id}-box-{box.get('slot')}", "tone": tone,
        "caption": caption, "hint": " ｜ ".join(bits),
        "inputs": [], "buttons": buttons,
    }


def train_rows(ctx: Context | None, *, max_rows: int = 0) -> dict:
    """火车页的逐车厢操作行：**每列车一块、每节车厢一行**（2026-10-31 用户口径）。

    「根据列车和车厢显示状态、需要的产品，添加装货，领取奖励操作」——
    所以这里把列车状态写进分组标题，把「要什么、库存多少」写进每一行，
    按钮就是这一节现在唯一能做的事（未装箱 → 装货；可领奖 → 领取奖励；已装 → 没有按钮）。

    一键那行（跑一轮 / 装箱名单）仍用 `checkin_rows` 里的 `farm-train` —— 那里有物品下拉；
    这里只补「一节一行」的颗粒度，不重复造按钮。

    `max_rows` **0 = 全量**（一列 3 节，全量也就十几行）；>0 时按每列车各截 N 行（自检用）。
    """
    snap = _train_snapshot(ctx)
    trains = snap["trains"]
    stock = snap["stock"]
    groups: list[dict] = []
    for train in trains:
        boxes = train["boxes"]
        if max_rows:
            boxes = boxes[:max_rows]
        if not train.get("is_unlock"):
            counts = [f"未解锁（Lv{train.get('unlock_level')}）"]
        else:
            counts = [TRAIN_STATUS_LABELS.get(int(train.get("train_status") or 0), "状态未知")]
            counts.append(f"待装 {sum(1 for box in train['boxes'] if int(box.get('box_status') or 0) == 0)}")
            ready_n = sum(1 for box in train["boxes"]
                          if int(box.get("box_status") or 0) == 2)
            if ready_n:
                counts.append(f"可领 {ready_n}")
        groups.append({
            "key": f"train-{train.get('train_item_id')}",
            "title": (f"{ftr.train_label(train.get('train_item_id'))} · "
                      f"{len(train['boxes'])} 节 ｜ " + " · ".join(counts)),
            "rows": [_train_box_row(train, box, stock) for box in boxes],
            "tone": "ok" if any(int(box.get("box_status") or 0) == 2 for box in train["boxes"])
            else "info",
        })
    return {"groups": groups,
            "boxes": sum(len(train["boxes"]) for train in trains)}


def shortage_gaps(order, stock: dict) -> list[dict]:
    """这单缺什么（`[{item_id, need, have, short}]`）—— 行内只显示短的缺货摘要。"""
    out: list[dict] = []
    for item_id, need in sorted(order.demand().items()):
        have = int(stock.get(item_id) or 0)
        if have < need:
            out.append({"item_id": item_id, "need": need, "have": have, "short": need - have})
    return out


def _order_id(params: dict) -> int | None:
    value = pl.num(params.get("order_id"))
    return int(value) if value is not None else None


def _delete_rank(verdict: dict) -> tuple[int, int]:
    """删单的优先次序：**名单命中**最优先，其次「零库存」，最后「超时」。

    不排序的话就按订单板顺序取前 N 个，名单里的单可能一直排在后面、
    每轮都轮不到 → 看起来像「命中名单却没删」。
    """
    reasons = "；".join(verdict.get("reasons") or ())
    return (0 if reasons.startswith("名单") else 1,
            0 if "零库存" in reasons else 1)


def _delete_quota(hits: list, max_delete: int) -> int:
    """本轮删几单：常规 `max_delete`，但名单命中多少就至少放多少（上限 7 槽）。"""
    named = sum(1 for _order, verdict in hits
                if "；".join(verdict.get("reasons") or ()).startswith("名单"))
    return min(sp.MAX_DELETE_HARD_CAP, max(int(max_delete), named))


def _auto_delete_list(orders: list, stock: dict, *, store, max_delete: int | None = None):
    """按订单规则挑出该删的单 → `(待删 [(order, verdict)], 策略, 规则, 工厂, 空地id)`。

    `max_delete` 不传就用 `store_policy.MAX_DELETE_PER_ROUND`（与真正执行时同一口径，
    预演跟实跑一样多 —— 以前预演固定 2、执行 4/6，用户看到的「该删没删」有一部分就是它）。
    """
    rules_map = sp.rules(store)
    policies_map = sp.policies(store)
    factories = sp.factory_list(store)
    fields = [int(row["id"]) for row in sp.free_fields(store)]
    all_fields = sp.field_total(store)
    hits = []
    pending_map = sp.pending(store, factories=factories)
    for order in orders:
        if getattr(order, "finished", False):
            continue
        verdict = sp.judge_order(order, stock_now=stock, policies_map=policies_map,
                                 factories=factories, fields=fields, rules_map=rules_map,
                                 pending_now=pending_map, field_total=all_fields)
        if verdict["delete"]:
            hits.append((order, verdict))
    hits.sort(key=lambda pair: _delete_rank(pair[1]))
    limit = sp.MAX_DELETE_PER_ROUND if max_delete is None else int(max_delete)
    return (hits[:_delete_quota(hits, limit)], policies_map, rules_map, factories, fields)


def _preview_production(preview: Preview, ctx: Context, tasks: list,
                        factories_by_id: dict | None = None) -> None:
    """把生产任务换算成「将要发出的请求」挂到预演上（工厂一锅一条、补种一批一条）。"""
    factory_by_id = factories_by_id or {int(f.id): f for f in sp.factory_list(ctx.store)}
    for task in tasks:
        try:
            if task.kind == "produce":
                factory = factory_by_id.get(int(task.factory_id or 0))
                if factory is None:
                    preview.problems.append(f"找不到工厂 {task.factory_id}")
                    continue
                for _ in range(max(1, int(task.runs))):
                    batch = fl.plan_produce(factory, task.item_id, token=ctx.token, fv=ctx.fv)
                    fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
                    preview.requests.append(_request_entry(
                        f"排产 {fl.product_label(task.item_id)} @ {factory.name}", batch,
                        ctx.token))
            else:
                wanted = set(task.field_ids)
                rows = [row for row in ctx.store.table_rows("farm_field")
                        if int(row.get("id") or 0) in wanted]
                for plan in pl.chunk_plans(task.item_id, rows):
                    batch = pl.plan_batch(plan, token=ctx.token, fv=ctx.fv)
                    pl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
                    preview.requests.append(_request_entry(
                        f"补种 {plan.name} {plan.count} 块", batch, ctx.token))
        except SystemExit as exc:
            preview.problems.append(str(exc).strip())
            return


def _prepare_order_auto(preview: Preview, ctx: Context, orders: list, stock: dict) -> Preview:
    """`order.auto` 的预演：删几单、补什么、这一轮会交哪几单 —— 全部摆出来，一条不发。"""
    finished = [o for o in orders if o.finished]
    pending = [o for o in orders if not o.finished]
    deletes, policies_map, rules_map, factories, fields = _auto_delete_list(
        pending, stock, store=ctx.store)
    if not policies_map:
        preview.notes.append("还没有任何物品策略：零库存的订单会按规则 2 删除；"
                             "要自动生产请先在仓库页对应物品行把「生产」打开")
    deleted_ids = {order.order_id for order, _ in deletes}
    stay = [o for o in pending if o.order_id not in deleted_ids]

    preview.lines.append(f"规则：名单 {len(rules_map['blacklist'])} 件 ｜ 最长 "
                         f"{rules_map['max_hours']:g} 小时 ｜ 零库存删单 "
                         f"{'开' if rules_map['delete_zero'] else '关'}")
    for order, verdict in deletes:
        preview.lines.append(f"  删单：{order.label()} ← {'；'.join(verdict['reasons'])}")
    if not deletes:
        preview.lines.append("  本轮没有命中删除规则的订单")

    # 缺货需求（与 auto_round 同口径：只算开了自动生产、且不超过上限的部分）
    demand: dict[int, int] = {}
    for order in stay:
        for gap in ol.shortage(order, stock):
            item_id, short = int(gap["item_id"]), int(gap["short"])
            policy = policies_map.get(item_id)
            if policy is None or not policy.auto_produce:
                continue
            if policy.max_count:
                room = max(0, policy.max_count - int(stock.get(item_id, 0)))
                short = min(short, room) if room else 0
            if short > 0:
                demand[item_id] = demand.get(item_id, 0) + short
    tasks, notes = sp.plan_production(ctx.store, demand=demand, policies_map=policies_map,
                                      factories=factories, fields=sp.free_fields(ctx.store))
    preview.notes += notes
    for task in tasks:
        preview.lines.append(f"  补货：{task.describe()}")

    picks, plan_notes = ol.plan_submit(stay, stock, max_orders=ol.DEFAULT_MAX_ORDERS)
    preview.notes += plan_notes
    if picks:
        preview.lines.append(
            f"  提交 {len(picks)} 单（单轮上限 {ol.DEFAULT_MAX_ORDERS}，"
            f"每单隔 {ol.DEFAULT_DELAY:g} 秒）：")
        for order in picks:
            preview.lines.append(f"    · {order.describe()}")
    else:
        preview.notes.append("这一轮没有可提交的订单（货不够 / 倒计时 / 已提交等完成）")

    if not finished and not deletes and not tasks and not picks:
        # ⚠ 别只写「什么都不用做」：订单明明缺着牛奶/奶油，用户看到这句就会以为
        # 「订单缺的东西没有自动生产」（2026-10-18 的原话）。把缺的货**按来源分组**列出来：
        # 工厂缺的看排产 notes，养殖缺的明确写「等养殖通道收」—— 两条通道的等待对象不同。
        gaps: dict[int, int] = {}
        for order in stay:
            for gap in ol.shortage(order, stock):
                iid = int(gap["item_id"])
                gaps[iid] = max(gaps.get(iid, 0), int(gap["short"]))
        by_source: dict[str, list[str]] = {}
        for iid, short in sorted(gaps.items(), key=lambda kv: -kv[1]):
            source = sp.item_source(iid)[0]
            by_source.setdefault(source, []).append(f"{sp.name_of(iid)}×{short}")
        bits = ["、".join(names) + (f"（{sp.SOURCE_LABELS[src]}）")
                for src, names in by_source.items()]
        detail = "；".join(bits) if bits else "（没有缺货）"
        preview.problems.append(
            f"这一轮排不出新任务：还缺 {detail} —— "
            "养殖产物等养殖通道到点收（工厂做不了），工厂货看上面「缺建筑 / 没空地 / 在产」的说明")
        return preview

    # ---- 请求清单（真发时执行层会逐条重算 ts/签名）----
    steps: list[tuple[str, object]] = [("query", None)]
    steps += [("reward", order) for order in finished]
    steps += [("refuse", order) for order, _ in deletes]
    for kind, order in steps:
        try:
            batch = ol.plan_batch(kind, order_id=(order.order_id if order else None),
                                  token=ctx.token, fv=ctx.fv)
            ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        except SystemExit as exc:
            preview.problems.append(str(exc).strip())
            return preview
        label = (f"{ol.KIND_LABELS[kind]} {order.label()}" if order else ol.KIND_LABELS[kind])
        preview.requests.append(_request_entry(label, batch, ctx.token))

    factory_by_id = {int(f.id): f for f in factories}
    _preview_production(preview, ctx, tasks, factory_by_id)
    if picks:
        try:
            batch = ol.plan_batch("accomplish", order_id=picks[0].order_id, token=ctx.token,
                                  fv=ctx.fv)
            ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            preview.requests.append(_request_entry(f"提交 {picks[0].label()}", batch, ctx.token))
        except SystemExit as exc:
            preview.problems.append(str(exc).strip())
            return preview

    preview.targets = {"mode": "auto", "deletes": [o.order_id for o, _ in deletes],
                       "picks": [o.order_id for o in picks]}
    preview.expected = [
        "删除的单会由服务端换成同槽位的新单（msg 66），不扣货、不给收益",
        "排产按响应回写队列与原料；补种按响应回写地块、扣金币",
        "提交只发一单：扣货 → 同槽位新单 → 等几秒再取一次 → 领掉已完成的奖",
        f"整轮共 {len(preview.requests)} 条请求，每次之间带随机抖动（{sp.DEFAULT_DELAY[0]:g}"
        f"~{sp.DEFAULT_DELAY[1]:g} 秒）",
    ]
    return preview


def _prepare_order(action: dict, ctx: Context) -> Preview:
    """订单预演：算清这一动作会发哪几条请求（**一条都不发**）。

    三种形态：

    * `order.refresh`   —— 只发一条 order/query；
    * `order.run`       —— 「query → 领奖 ×n → 提交 ×n」的整轮脚本；
    * 单个动作           —— 先按本地判定确认这单现在真能提交/领奖/删除，再算那一条请求。
    """
    params = dict(action.get("params") or {})
    action_id = str(action.get("id") or "")
    order_id = _order_id(params)
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：订单要能对账库存与板子，拒绝执行")
        return preview

    orders = order_list(ctx)
    stock = ol.stock_map(ctx.store)

    # ---- 取最新订单 ----
    if action_id == "order.refresh":
        gap = ol.query_too_soon(ctx.store)
        if gap:
            preview.problems.append(f"距上次取订单只有 {gap / 1000:.1f} 秒"
                                    f"（下限 {ol.ORDER_QUERY_MIN_MS / 1000:.0f} 秒）—— 先别发，防「秒问」")
            return preview
        try:
            batch = ol.plan_batch("query", token=ctx.token, fv=ctx.fv)
            ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        except SystemExit as exc:
            preview.problems.append(str(exc).strip())
            return preview
        preview.requests.append(_request_entry("取最新订单 order/query", batch, ctx.token))
        preview.lines.append(f"当前板上有 {len(orders)} 单（取回后整块对齐，旧的清掉）")
        preview.expected = ["订单板对齐到服务端当前状态（新增/更新/移除都记下来）",
                            "不影响仓库与金币（只读请求）"]
        return preview

    # ---- 订单板每日奖励：10 / 20 单档，只领服务端说「可领取」的 ----
    if action_id == "order.box":
        daily = ol.daily_of(ctx.store)
        order_count, boxes = daily.get("order_count"), daily.get("boxes") or []
        if order_count is None and not boxes:
            preview.problems.append("还没取过订单板（缺 orderCount / boxList）—— "
                                    "先点「取最新订单」读一次")
            return preview
        want = int(sp.num((action.get("params") or {}).get("box_index")) or 0)
        ready = ol.ready_boxes(boxes, order_count)
        if want:
            if want not in ready:
                row = next((r for r in ol.plan_boxes(boxes, order_count)
                            if r["box_index"] == want), None)
                state = ol.box_state_label(row["state"]) if row else "不在今天的两档里"
                preview.problems.append(f"{want} 单档现在不能领：{state}")
                return preview
            ready = [want]
        if not ready:
            preview.problems.append(ol.boxes_text(boxes, order_count)
                                    + " —— 两档都没有可领的")
            return preview
        for box_index in ready:
            try:
                batch = ol.plan_batch("box", box_index=box_index, token=ctx.token, fv=ctx.fv)
                ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            except SystemExit as exc:
                preview.problems.append(str(exc).strip())
                return preview
            preview.requests.append(_request_entry(f"领 {box_index} 单档奖励", batch, ctx.token))
        preview.targets = {"mode": "boxes", "box_indexes": list(ready)}
        preview.lines.append(ol.boxes_text(boxes, order_count))
        for box_index in ready:
            box = next((b for b in boxes if b.box_index == box_index), None)
            if box is not None:
                preview.lines.append(f"  {box.label()}：{box.reward_text()}")
        preview.expected = [
            "每档一条 order/boxreward（`box_index=10` / `box_index=20`，无彩虹币参数）",
            "到手物品按响应 msg 102 的 items_inc 记账；两档状态按响应 msg 226 的 boxList 更新",
            "领过的档 `getStatus` 变 2，本地不再重复点（服务端也会拒）",
        ]
        return preview

    # ---- 自动跑一轮（删单 + 补货 + 逐单提交）----
    if action_id == "order.auto":
        return _prepare_order_auto(preview, ctx, orders, stock)

    # ---- 只按规则删单（不提交、不补货）----
    if action_id == "order.cleanup":
        deletes, _policies, rules_map, _factories, _fields = _auto_delete_list(
            [o for o in orders if not o.finished], stock, store=ctx.store)
        if not deletes:
            preview.problems.append("没有命中删除规则的订单（名单 / 零库存 / 超时都为空）")
            return preview
        steps = [("query", None)] + [("refuse", order) for order, _ in deletes]
        for kind, order in steps:
            try:
                batch = ol.plan_batch(kind, order_id=(order.order_id if order else None),
                                      token=ctx.token, fv=ctx.fv)
                ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            except SystemExit as exc:
                preview.problems.append(str(exc).strip())
                return preview
            label = f"{ol.KIND_LABELS[kind]} {order.label()}" if order else ol.KIND_LABELS[kind]
            preview.requests.append(_request_entry(label, batch, ctx.token))
        for order, verdict in deletes:
            preview.lines.append(f"删单：{order.label()} ← {'；'.join(verdict['reasons'])}")
        preview.lines.append(f"规则：名单 {len(rules_map['blacklist'])} 件 ｜ "
                             f"上限 {rules_map['max_hours']:g} 小时 ｜ 零库存删单 "
                             f"{'开' if rules_map['delete_zero'] else '关'}")
        preview.targets = {"mode": "cleanup", "deletes": [o.order_id for o, _ in deletes]}
        preview.expected = ["每删一单，服务端把该槽位换成一张新单（msg 66）",
                            "不扣货、不给收益；新单下一轮再判"]
        return preview

    # ---- 跑一轮完整流程（手动「只提交一单」：这里**不批量**，一次就交最优的一单）----
    if action_id == "order.run":
        finished = [o for o in orders if o.finished]
        picks, notes = ol.plan_submit([o for o in orders if not o.finished], stock,
                                      max_orders=1)
        preview.notes = list(notes)
        if not finished and not picks:
            preview.problems.append("没有可领奖（status=1）或可提交（货齐/不在倒计时）的订单 —— "
                                    "先「取最新订单」或先种/收/造出这些货")
            return preview
        steps: list[tuple[str, object]] = [("query", None)]
        steps += [("reward", order) for order in finished]
        steps += [("accomplish", order) for order in picks]
        preview.targets = {"mode": "run", "steps": steps}
        # 展示每一条（真发时执行层会重算 ts/签名，这里只让人看清「要发什么」）
        for kind, order in steps:
            try:
                batch = ol.plan_batch(kind, order_id=(order.order_id if order else None),
                                      token=ctx.token, fv=ctx.fv)
                ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
            except SystemExit as exc:
                preview.problems.append(str(exc).strip())
                return preview
            label = (f"{ol.KIND_LABELS[kind]} {order.label()}" if order
                     else ol.KIND_LABELS[kind])
            preview.requests.append(_request_entry(label, batch, ctx.token))
        preview.lines.append(
            f"{len(finished)} 单待领奖 + {len(picks)} 单可提交 → 一共 {len(preview.requests)} 条请求"
            f"（提交之间隔 {ol.DEFAULT_DELAY:g} 秒，提交完等 {ol.DEFAULT_WAIT:g} 秒再取一次）")
        for order in picks:
            preview.lines.append(f"  提交：{order.describe()}")
        for order in finished:
            preview.lines.append(f"  领奖：{order.describe()}")
        preview.expected = [
            f"每交一单：扣掉它要的货（以响应 items_cost 为准）→ 同槽位换一张新单 → 记一条 submit 流水",
            f"每领一单：金币 +coin（以 msg 103 的 gold_inc 为准）→ 那单从板上摘掉 → 记一条 reward 流水",
            "等几秒再取一次，是为了让服务端把「刚交的单」标成已完成（status=1）再领奖",
        ]
        return preview

    # ---- 单个动作 ----
    kind = {"order.submit": "accomplish", "order.reward": "reward",
            "order.refuse": "refuse"}.get(action_id)
    if kind is None:
        preview.problems.append(f"不认识的动作：{action_id}")
        return preview
    order = next((o for o in orders if o.order_id == int(order_id or 0)), None)
    if order is None:
        preview.problems.append(f"订单 {order_id} 不在板上（先点「取最新订单」或核对订单号）")
        return preview
    code, why = ol.check_order(order, stock)
    if kind == "accomplish" and code != "submit":
        preview.problems.append(f"这单现在不能交：{why}")
    elif kind == "reward" and code not in ("reward", "submitted"):
        preview.problems.append(f"这单还没完成（{why}）—— 先提交，或等几秒再领")
    elif kind == "refuse" and order.finished:
        preview.problems.append("这单已经完成了 —— 该领奖，删掉就白干（本地拒绝删除）")

    preview.targets = {"mode": "single", "kind": kind, "order": order}
    preview.lines.append(order.describe())
    preview.lines.append(f"本地判定：{why}")
    if preview.problems:
        return preview
    try:
        batch = ol.plan_batch(kind, order_id=order.order_id, token=ctx.token, fv=ctx.fv)
        ol.verify_batch(batch, token=ctx.token, fv=ctx.fv)
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview
    preview.requests.append(_request_entry(f"{ol.KIND_LABELS[kind]} {order.label()}", batch,
                                           ctx.token))
    if kind == "accomplish":
        preview.expected = [
            f"按响应 items_cost 扣货：{order.demand_text()}",
            "同槽位换上服务端给的新单（msg 47）",
            f"等 {ol.DEFAULT_WAIT:g} 秒后自动取一次订单，完成的奖顺手领掉",
            "记一条 submit 流水（幂等键 = 请求 ts + 订单号）",
        ]
    elif kind == "reward":
        preview.expected = [
            f"金币 +{order.coin}、经验 +{order.exp}（以 msg 103 为准，"
            f"额外 +{order.gold_bonus}/+{order.exp_bonus} 仅界面展示）",
            "这单从订单板上摘掉",
            "记一条 reward 流水",
        ]
    else:
        preview.expected = [
            "这单从板上删掉，服务端给同槽位一张新单（msg 66）",
            "记一条 refuse 流水（不扣货、不给收益）",
        ]
    return preview


def _run_order(preview: Preview, ctx: Context, *, sink=None, sender=None,
               delay: float | None = None, timeout: float | None = None) -> Outcome:
    """执行订单动作（真发）。**约定与其它动作一致**：预演绝不发包，执行时逐条重算 ts/签名。"""
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = ol.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE

    def _absorb(report, count_sent: bool = True) -> None:
        """把 order_lover 的一轮报告并进 Outcome。"""
        if count_sent:
            outcome.sent += int(getattr(report, "sent", 0))
        outcome.reports += list(getattr(report, "applied", []) or [])
        outcome.lines += list(getattr(report, "lines", lambda: [])())
        for step in getattr(report, "steps", []) or []:
            for path in (step.request_path, step.response_path):
                if path:
                    outcome.paths.append(path)
        outcome.errors += list(getattr(report, "errors", []) or [])

    mode = plan.get("mode")

    if mode == "refresh":
        step = ol.perform("query", token=ctx.token, fv=ctx.fv, timeout=timeout,
                          use_proxy=use_proxy, sender=send, sink=sink)
        outcome.sent += 1
        if step.error:
            outcome.errors.append(step.error)
            return outcome
        applied = ol.apply_query(ctx.store, step.doc)
        outcome.reports.append(applied)
        outcome.lines += applied.lines()
        if applied.errors:
            outcome.errors += applied.errors
        outcome.ok = applied.ok
        return outcome

    if mode == "boxes":
        _emit(sink, f"→ 领订单板每日奖励：{','.join(str(i) for i in plan.get('box_indexes') or [])}"
                    " 单档")
        report = ol.claim_boxes(ctx.store, send=True, sender=send, token=ctx.token, fv=ctx.fv,
                                timeout=timeout, use_proxy=use_proxy,
                                box_indexes=list(plan.get("box_indexes") or []) or None,
                                delay=delay or ol.DEFAULT_DELAY, sink=sink)
        _absorb(report)
        outcome.ok = report.ok and report.sent > 0
        return outcome

    if mode == "auto":
        _emit(sink, f"→ 自动跑一轮：取单 → 领奖 → 按规则删单 → 缺货补货 → 交最多 "
                    f"{ol.DEFAULT_MAX_ORDERS} 单")
        report = ol.auto_round(ctx.store, send=True, sender=send, token=ctx.token, fv=ctx.fv,
                               timeout=timeout, use_proxy=use_proxy, produce_sender=send,
                               delay=delay or ol.DEFAULT_DELAY, sink=sink)
        _absorb(report)
        for line in report.produced:
            outcome.lines.append(f"  补货：{line}")
        # 顺带领订单板每日奖励：够 10 / 20 单才发，已领过的不会重复发
        boxes = ol.claim_boxes(ctx.store, send=True, sender=send, token=ctx.token, fv=ctx.fv,
                               timeout=timeout, use_proxy=use_proxy,
                               delay=delay or ol.DEFAULT_DELAY, sink=sink)
        if boxes.steps or boxes.errors:
            _absorb(boxes)
        outcome.ok = (report.ok and report.sent > 0) or bool(boxes.sent)
        return outcome

    if mode == "cleanup":
        _emit(sink, "→ 按规则删单：取单 → 领奖 → 删掉没救的 | 不提交")
        report = ol.auto_round(ctx.store, send=True, sender=send, token=ctx.token, fv=ctx.fv,
                               timeout=timeout, use_proxy=use_proxy, auto_produce=False,
                               submit=False, max_delete=4,
                               delay=delay or ol.DEFAULT_DELAY, sink=sink)
        _absorb(report)
        outcome.ok = report.ok and report.sent > 0
        return outcome

    if mode == "run":
        report = ol.run_round(ctx.store, send=True, sender=send, token=ctx.token, fv=ctx.fv,
                              wait=ol.DEFAULT_WAIT, max_orders=1,
                              delay=delay, timeout=timeout, use_proxy=use_proxy,
                              refresh=True, sink=sink)
        _absorb(report)
        outcome.ok = report.ok and bool(report.submitted or report.rewarded)
        if not outcome.ok and not outcome.errors:
            outcome.errors.append("这一轮没有提交/领到任何订单（货不够或在等完成）")
        return outcome

    if mode == "single":
        order = plan.get("order")
        kind = plan.get("kind")
        if order is None or kind is None:
            outcome.errors.append("预演里没有订单 —— 拒绝执行")
            return outcome
        kwargs = dict(send=True, sender=send, token=ctx.token, fv=ctx.fv, timeout=timeout,
                      use_proxy=use_proxy, delay=delay, sink=sink)
        if kind == "accomplish":
            report = ol.submit_orders(ctx.store, [order.order_id], wait=ol.DEFAULT_WAIT, **kwargs)
            ok_flag = bool(report.submitted)
        elif kind == "reward":
            report = ol.reward_orders(ctx.store, [order.order_id], **kwargs)
            ok_flag = bool(report.rewarded)
        else:
            report = ol.refuse_orders(ctx.store, [order.order_id], **kwargs)
            ok_flag = bool(report.refused)
        _absorb(report)
        outcome.ok = report.ok and ok_flag
        if not outcome.ok and not outcome.errors:
            outcome.errors.append(f"{ol.KIND_LABELS.get(kind, kind)}没有生效（看上面的说明）")
        return outcome

    outcome.errors.append("预演结果里没有可执行内容 —— 拒绝执行")
    return outcome


def _pending_recoveries(ctx: Context) -> list[dict]:
    """扫落盘的响应文件，挑出「发出去过、但还没入账」的那些（幂等键比对流水表）。

    幂等键的口径与脚本一致：发送时的 `source` 是 `crops-harvest:<ts>` /
    `factory-harvest:<ts>`，而**流水表里**存的是逐块地/逐产品的
    `crops-harvest:<ts>:<item_id>:<field_id>` / `factory-harvest:<ts>:<product_id>`
    —— 所以要按**前缀**比对「有没有产生过流水」。
    """
    if ctx.store is None or not OUT_DIR.is_dir():
        return []
    applied: dict[str, list[str]] = {"crops-harvest": [], "crops-plant": [],
                                     "factory-harvest": [], "factory-produce": [],
                                     "factory-cancel": [], "animals-feed": [],
                                     "animals-harvest": [],
                                     "order-query": [], "order-accomplish": [],
                                     "order-reward": [], "order-refuse": []}
    table_of = {"crops-harvest": "harvest_log", "crops-plant": "plant_log",
                "factory-harvest": "factory_log", "factory-produce": "factory_log",
                "factory-cancel": "factory_log", "animals-feed": "animal_log",
                "animals-harvest": "animal_log"}
    # 订单的幂等键形如 `order:<submit|reward|refuse>:<请求ts>:<订单号>`，
    # 与文件名 `order-<accomplish|reward|refuse>-<请求ts>-<订单号>` 只是措辞不同 ——
    # accomplish 对应 submit，所以单独映射一份前缀。
    order_prefix = {"order-accomplish": "order:submit", "order-reward": "order:reward",
                    "order-refuse": "order:refuse"}
    for family, table in table_of.items():
        for row in ctx.store.query(f"SELECT DISTINCT source FROM {table} "
                                   "WHERE source IS NOT NULL"):
            applied[family].append(str(row.get("source") or ""))
    for family, prefix in order_prefix.items():
        for row in ctx.store.query("SELECT DISTINCT source FROM order_log "
                                   "WHERE source IS NOT NULL"):
            source = str(row.get("source") or "")
            if source.startswith(prefix + ":"):
                applied[family].append(source)

    out = []
    for path in (sorted(OUT_DIR.glob("crops-*.resp.txt"))
                 + sorted(OUT_DIR.glob("factory-*.resp.txt"))
                 + sorted(OUT_DIR.glob("animals-feed-*.resp.txt"))
                 + sorted(OUT_DIR.glob("animals-harvest-*.resp.txt"))
                 + sorted(OUT_DIR.glob("order-*.resp.txt"))):
        match = RESP_NAME.match(path.name)
        if not match:
            continue
        family, ts, tail = match.group(1), int(match.group(2)), match.group(3)
        if family.startswith("order-"):
            # 订单的幂等键就是 `order:<kind>:<请求ts>:<订单号>`
            kind = order_prefix.get(family, "").split(":", 1)[-1]
            source = f"order:{kind}:{ts}:{tail}"
            if family == "order-query":
                # query 是全量对齐（幂等）：只在板子比这份响应旧时才值得补
                stamp = ctx.store.order_board_stamp() or 0
                if stamp >= ts:
                    continue
                source = f"order:query:{ts}"
            elif source in applied[family]:
                continue
        else:
            source = f"{family}:{ts}"
            if any(seen == source or seen.startswith(f"{source}:") for seen in applied[family]):
                continue
        import lover_db

        try:
            doc, meta = lover_db.read_report(path)
        except Exception:  # noqa: BLE001 —— 半截文件就别当补账对象
            continue
        if not isinstance(doc, dict) or doc.get("result") != 1:
            continue                                   # 当时没被受理：不该补账
        out.append({"family": family, "ts": ts,
                    "item_id": int(tail) if family.startswith("crops") else None,
                    "product_id": int(tail) if family == "factory-cancel" else None,
                    "feed_product_id": int(tail) if family == "animals-feed" else None,
                    "order_id": int(tail) if family.startswith("order-") else None,
                    "path": path, "source": source, "meta": meta, "doc": doc})
    return out


def _prepare_warehouse(action: dict, ctx: Context) -> Preview:
    """仓库策略类动作的预演：保存一件物品的策略 / 按策略补货 / 按策略出售 / 铺清单。

    保存策略与铺清单都是**纯本地写**（不动服务端），所以预演只显示「会改成什么」；
    补货与出售会发包，预演把每一条请求都算出来。
    """
    params = dict(action.get("params") or {})
    action_id = str(action.get("id") or "")
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：库存策略存在库里，拒绝执行")
        return preview

    if action_id == "warehouse.policy.save":
        item_id = sp.num(params.get("item_id"))
        if item_id is None:
            preview.problems.append("没有选物品（item_id 为空）")
            return preview
        current = sp.policy_of(ctx.store, item_id)
        low = sp.num(params.get("min_count"))
        high = sp.num(params.get("max_count"))
        low = current.min_count if low is None else max(0, low)
        high = current.max_count if high is None else max(0, high)
        produce = (str(params.get("auto_produce")) == "1" if params.get("auto_produce") is not None
                   else current.auto_produce)
        sell = (str(params.get("auto_sell")) == "1" if params.get("auto_sell") is not None
                else current.auto_sell)
        if high and low > high:
            preview.problems.append(f"下限 {low} 不能大于上限 {high}")
            return preview
        stock_now = sp.stock(ctx.store).get(item_id, 0)
        preview.local = True
        preview.targets = {"mode": "policy", "item_id": item_id, "min_count": low,
                           "max_count": high, "auto_produce": produce, "auto_sell": sell}
        preview.lines.append(f"{sp.label_of(item_id)} ｜ 现有 {stock_now} ｜ "
                             f"改成 {low}~{high} ｜ 自动生产 {'开' if produce else '关'} ｜ "
                             f"自动出售 {'开' if sell else '关'}")
        preview.expected = [
            "只改本地库里的 item_policy（不发包）",
            "「自动生产」只管订单缺货时要不要排（补货不看它：能生产就生产）",
            "自动出售打开后：高于上限的部分会被卖掉（market/sale）",
        ]
        return preview

    if action_id == "warehouse.policy.drop":
        item_id = sp.num(params.get("item_id"))
        if item_id is None:
            preview.problems.append("没有选物品（item_id 为空）")
            return preview
        current = sp.policy_of(ctx.store, item_id)
        preview.local = True
        preview.targets = {"mode": "drop", "item_id": item_id,
                           "had_policy": bool(current.configured)}
        if current.configured:
            preview.lines.append(f"{sp.label_of(item_id)} ｜ 移出监控（删掉策略行，退出逐物品清单）")
        else:
            preview.lines.append(f"{sp.label_of(item_id)} ｜ 移出监控（本来没有策略行，"
                                 "只记进「已移出」名单）")
        preview.expected = [
            "只改本地库（不发包、不动库存）",
            "之后它不再参与自动补货 / 自动出售，也不再出现在逐物品清单里",
            "它是「默认全在清单里」的唯一例外 —— 随时可以在顶部「加回监控」里加回来",
        ]
        return preview

    if action_id == "warehouse.seed":
        existing = sp.policies(ctx.store)
        missing = [item_id for item_id in sp.seed_candidates(ctx.store)
                   if item_id not in existing]
        preview.targets = {"mode": "seed"}
        preview.local = True
        preview.lines.append(f"当前已有策略 {len(existing)} 件；将新增 {len(missing)} 件"
                             "（自动开关默认关）")
        preview.expected = ["按配置表补齐两个仓库的物品清单（不发包）",
                            "之后逐件设置上下限与自动开关"]
        return preview

    if action_id == "warehouse.restock":
        # 快照太旧时只排工厂、不补种（空地是过时信息，种下去只会 20006「农场状态错误」）
        allow_plant = str(params.get("allow_plant", "1")) != "0"
        tasks, notes = sp.plan_fill(ctx.store, allow_plant=allow_plant)
        preview.notes += notes
        preview.lines += [task.describe() for task in tasks]
        preview.targets = {"mode": "restock", "allow_plant": allow_plant}
        _preview_production(preview, ctx, tasks)
        if not tasks:
            preview.problems.append("这轮排不出工厂任务（工厂没空位 / 仓库放不下 / 原料不够，"
                                    "原因见上面）—— 鸡蛋、牛奶这类养殖产物不归这里，"
                                    "等养殖通道收货")
            return preview
        preview.expected = ["按耗时最短排序：工厂货每锅一条 factory/produce",
                            "缺原料的作物：每 12 块地一条 crops/plant（与设备端分批一致）",
                            "排产/补种之后按响应回写队列、地块、金币与原料"]
        return preview

    if action_id == "warehouse.sell":
        tasks, notes = sp.plan_sales(ctx.store)
        preview.notes += notes
        preview.targets = {"mode": "sell"}
        for task in tasks:
            try:
                batch = sp.plan_sale_batch(task.item_id, task.count, token=ctx.token, fv=ctx.fv)
                sp.verify_sale_batch(batch, token=ctx.token, fv=ctx.fv)
            except SystemExit as exc:
                preview.problems.append(str(exc).strip())
                return preview
            preview.requests.append(_request_entry(f"出售 {task.name}×{task.count}", batch,
                                                   ctx.token))
            preview.lines.append(task.describe())
        if not tasks:
            preview.problems.append("没有高于上限且开了自动出售的物品")
            return preview
        preview.expected = ["market/sale：item_id + count（一条一种物品）",
                            "卖出后扣仓库、金币按响应入账（写入 sale_log）",
                            "只卖到上限为止，不会把库存清空"]
        return preview

    preview.problems.append(f"不认识的仓库动作：{action_id}")
    return preview


def _run_warehouse(preview: Preview, ctx: Context, *, sink=None, sender=None,
                   delay: float | None = None, timeout: float | None = None) -> Outcome:
    """执行仓库策略类动作（本地写策略 / 排产补货 / 出售）。"""
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行")
        return outcome
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    mode = plan.get("mode")
    timeout = ctx.timeout if timeout is None else timeout
    send = sender or SENDER_OVERRIDE

    if mode == "policy":
        # `save_policy` 内部会顺手 `unhide_item`：手动保存过 = 要它回来（移出监控的反操作）
        policy = sp.save_policy(ctx.store, plan["item_id"], min_count=plan["min_count"],
                                max_count=plan["max_count"],
                                auto_produce=plan["auto_produce"],
                                auto_sell=plan["auto_sell"], note="看板设置")
        outcome.lines.append(f"已保存：{policy.describe()}")
        outcome.ok = True
        return outcome

    if mode == "drop":
        removed = ctx.store.drop_item_policy(plan["item_id"])
        sp.hide_item(ctx.store, plan["item_id"])   # 退出清单（清单是全集，只能靠名单排除）
        name = sp.label_of(plan["item_id"])
        if removed:
            outcome.lines.append(f"已移出监控：{name}（删掉 {removed} 行策略，"
                                 "可在顶部「加回监控」加回）")
        else:
            outcome.lines.append(f"已移出监控：{name}（本来没有策略行，"
                                 "只记进「已移出」名单；可在顶部「加回监控」加回）")
        outcome.ok = True
        return outcome

    if mode == "seed":
        added = sp.seed_policies(ctx.store)
        outcome.lines.append(f"已补齐 {added} 件物品的默认策略（自动开关默认关）")
        outcome.ok = True
        return outcome

    if mode == "restock":
        tasks, notes = sp.plan_fill(ctx.store, allow_plant=bool(plan.get("allow_plant", True)))
        outcome.lines += notes
        report = sp.run_tasks(ctx.store, tasks, send=True, token=ctx.token, fv=ctx.fv,
                              timeout=timeout, use_proxy=ctx.use_proxy, sender=send,
                              delay=sp.DEFAULT_DELAY, sink=sink)
        outcome.sent += report.sent
        outcome.lines += report.lines()
        outcome.paths += report.paths
        outcome.errors += report.errors
        outcome.ok = report.ok and report.sent > 0
        return outcome

    if mode == "sell":
        tasks, notes = sp.plan_sales(ctx.store)
        outcome.lines += notes
        report = sp.sell_items(ctx.store, tasks, send=True, token=ctx.token, fv=ctx.fv,
                               timeout=timeout, use_proxy=ctx.use_proxy, sender=send,
                               delay=sp.DEFAULT_DELAY, sink=sink)
        outcome.sent += report.sent
        outcome.lines += report.lines()
        outcome.paths += report.paths
        outcome.errors += report.errors
        outcome.ok = report.ok and report.sent > 0
        return outcome

    outcome.errors.append(f"不认识的仓库动作模式：{mode}")
    return outcome


def _prepare_rule(action: dict, ctx: Context) -> Preview:
    """订单自动删除规则（纯本地配置，不发包）。"""
    params = dict(action.get("params") or {})
    action_id = str(action.get("id") or "")
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：规则存在库里，拒绝执行")
        return preview
    current = sp.rules(ctx.store)
    preview.local = True

    if action_id == "order.rule.save":
        try:
            hours = float(params.get("hours"))
        except (TypeError, ValueError):
            hours = float(current["max_hours"])
        hours = min(sp.MAX_MAX_HOURS, max(sp.MIN_MAX_HOURS, hours))
        preview.targets = {"mode": "hours", "hours": hours}
        preview.lines.append(f"预计生产超过 {hours:g} 小时的订单，会被自动删除")
        preview.lines.append(f"（当前设置：{current['max_hours']:g} 小时）")
        preview.expected = ["只改本地 meta（不发包）", "下一轮自动跑单时生效"]
        return preview

    item_id = sp.num(params.get("item_id"))
    if item_id is None:
        preview.problems.append("没有选物品（item_id 为空）")
        return preview
    if action_id == "order.blacklist.add":
        preview.targets = {"mode": "blacklist_add", "item_id": item_id}
        preview.lines.append(f"把 {sp.label_of(item_id)} 加入删单名单"
                             f"（当前名单 {len(current['blacklist'])} 件）")
        preview.expected = ["只改本地 meta（不发包）",
                            "之后订单需求里只要含这件物品，整单自动删除"]
        return preview
    if action_id == "order.blacklist.remove":
        preview.targets = {"mode": "blacklist_remove", "item_id": item_id}
        preview.lines.append(f"把 {sp.label_of(item_id)} 移出删单名单")
        preview.expected = ["只改本地 meta（不发包）"]
        return preview
    preview.problems.append(f"不认识的规则动作：{action_id}")
    return preview


def _run_rule(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """保存订单规则（本地写）。"""
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），拒绝执行")
        return outcome
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    mode = plan.get("mode")
    if mode == "hours":
        data = sp.save_rules(ctx.store, max_hours=plan["hours"])
        outcome.lines.append(f"已保存：预计超过 {data['max_hours']:g} 小时就删单")
    elif mode == "blacklist_add":
        data = sp.add_blacklist(ctx.store, plan["item_id"])
        outcome.lines.append("名单：" + ("、".join(sp.label_of(x) for x in data["blacklist"])
                                        or "（空）"))
    elif mode == "blacklist_remove":
        data = sp.remove_blacklist(ctx.store, plan["item_id"])
        outcome.lines.append("名单：" + ("、".join(sp.label_of(x) for x in data["blacklist"])
                                        or "（空）"))
    else:
        outcome.errors.append(f"不认识的规则模式：{mode}")
        return outcome
    outcome.ok = True
    return outcome


def _prepare_recover(action: dict, ctx: Context) -> Preview:
    """补账预演：列出「哪些落盘响应还没回写」（不发任何请求）。"""
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    pending = _pending_recoveries(ctx)
    preview.targets = pending
    if not pending:
        preview.problems.append("没有待补账的响应：落盘的响应都已经入过账了"
                                "（幂等键比对 harvest_log / plant_log 的 source 列）")
        return preview
    preview.lines.append(f"有 {len(pending)} 份响应还没入账：")
    for entry in pending:
        if entry["family"].startswith("order-"):
            what = {"order-query": "取订单（整块对齐）",
                    "order-accomplish": f"提交订单 {entry.get('order_id')}（扣货 + 换新单）",
                    "order-reward": f"领奖 订单 {entry.get('order_id')}（加金币）",
                    "order-refuse": f"删除订单 {entry.get('order_id')}（换新单）",
                    }.get(entry["family"], entry["family"])
        elif entry["family"] == "factory-cancel":
            what = f"取消生产 product {entry['product_id']}"
        elif entry["family"] == "animals-feed":
            what = (f"喂养（产物 {entry['feed_product_id']} "
                    f"{fa.name_of(entry['feed_product_id'])}）")
        elif entry["family"].startswith("factory"):
            what = f"工厂{('收获' if entry['family'].endswith('harvest') else '排产')}"
        else:
            what = f"{'收获' if entry['family'].endswith('harvest') else '种植'} " \
                   f"{pl.field_label(entry['item_id'])}"
        preview.lines.append(f"  · {entry['path'].name} → {entry['source']}（{what}）")
    preview.expected = ["按响应回写数据库（地块状态 + 仓库/金币 + 流水），"
                        "同一份响应重复执行不会重复加账"]
    return preview


def _prepare_checkin(action: dict, ctx: Context) -> Preview:
    """「每日想你 / 刷新 / 爱情树」预演 —— **不发包**，只把要发的接口逐条列出来。

    ⚠ 与农场的区别：这里没有 sig、没有 ts 签名，`body` 就是 `access_token` + 业务字段；
    请求条数是**计划值**（真正执行时按服务端当前状态决定做几步，比如树不缺就不浇水）。
    """
    action_id = str(action.get("id") or "")
    preview = Preview(action=action, title=action_title(action), origin="小程序链路（mp / tree）")
    state = checkin_mod.load_state()
    token = ctx.token
    masked = credentials.mask(token) if token else "（执行时按当前账号取）"

    def entry(label: str, method: str, url: str, body: dict) -> dict:
        pairs = dict(body)
        pairs["access_token"] = masked
        text = f"{method} {url}\n" + "&".join(f"{k}={v}" for k, v in pairs.items())
        return {"label": label, "ts": 0, "body": "", "request_text": text,
                "signing": "小程序链路不签名（无 sig）"}

    if action_id == "checkin.daily":
        punch = state.get("punch") or {}
        if checkin_mod.today_punched(state):
            preview.lines.append("本地状态：今天已经想过了（这一轮一条包都不发）")
            preview.problems.append(
                f"今天已经想过了{('（' + punch['at'] + '）') if punch.get('at') else ''} —— 不重复发包；"
                "明天 0 点后会自动打，或者点「只刷新」看今天的月历")
            return preview
        preview.lines.append("今天还没想她 —— 发 1 条写请求 + 4 条只读请求")
        preview.requests = [
            entry("读我的信息", "GET", f"{checkin_mod.BASE_MP}/my/info", {}),
            entry("想你了（打卡）", "POST", f"{checkin_mod.BASE_MP}/daily/miss",
                  {"form_id": "0"}),
            entry("本月打卡记录", "POST", f"{checkin_mod.BASE_MP}/daily/miss/record",
                  {"begin_year": "（本月）", "begin_month": "（本月）"}),
            entry("上月打卡记录（跨月连签用）", "POST", f"{checkin_mod.BASE_MP}/daily/miss/record",
                  {"begin_year": "（上月）", "begin_month": "（上月）"}),
            entry("纪念日列表", "POST", f"{checkin_mod.BASE_MP}/anni/list", {}),
        ]
        preview.expected = [
            "服务端记下「今天想你了」（result=1；已打过会回 2205，同样按成功处理）",
            "月历里今天变成 💘、连签 +1（如果昨天也打过）",
            "纪念日倒计时刷新（有月日没年份的按每年一次算）",
        ]
    elif action_id == "checkin.refresh":
        preview.lines.append("只读刷新：不打卡、不浇水、不领奖")
        preview.requests = [
            entry("读我的信息", "GET", f"{checkin_mod.BASE_MP}/my/info", {}),
            entry("本月打卡记录", "POST", f"{checkin_mod.BASE_MP}/daily/miss/record",
                  {"begin_year": "（本月）", "begin_month": "（本月）"}),
            entry("上月打卡记录（跨月连签用）", "POST", f"{checkin_mod.BASE_MP}/daily/miss/record",
                  {"begin_year": "（上月）", "begin_month": "（上月）"}),
            entry("纪念日列表", "POST", f"{checkin_mod.BASE_MP}/anni/list", {}),
            entry("爱情树状态", "POST", f"{checkin_mod.BASE_TREE}/v2/game/tree/getInfo", {}),
        ]
        preview.expected = [
            "页面月历 / 连签 / 纪念日 / 爱情树状态对齐到服务端当前值",
            "**一条写操作都没有**",
        ]
    else:                                    # checkin.tree
        tree = state.get("tree") or {}
        preview.lines.append("爱情树日常：登录奖励 → 浇水 → 晒太阳 → 随机爱心 → 容器爱心 → 施肥")
        if tree:
            preview.lines.append(
                f"当前：Lv{tree.get('level')} ｜ 爱心 {tree.get('hearts')}/{tree.get('heart_capacity')}"
                f" ｜ 肥料剩 {tree.get('fertilizer_left')} 次 ｜ "
                + ("需浇水" if tree.get("needs_water") else "不用浇水")
                + "、" + ("需晒太阳" if tree.get("needs_sun") else "不用晒太阳"))
        preview.notes.append("浇水/晒太阳只有「树缺」时才发；施肥按服务端剩余次数封顶"
                             "（默认最多 3 次，可在 checkin_config.json 改）")
        preview.requests = [
            entry("读树状态", "POST", f"{checkin_mod.BASE_TREE}/v2/game/tree/getInfo", {}),
            entry("每日登录奖励", "POST",
                  f"{checkin_mod.BASE_TREE}/v1/game/tree/fairyland/login/reward",
                  {"by_ad": "（看广告则 1）"}),
            entry("浇水 / 晒太阳", "POST", f"{checkin_mod.BASE_TREE}/v1/game/tree/op",
                  {"op": "1=浇水 / 2=晒太阳"}),
            entry("随机爱心", "POST",
                  f"{checkin_mod.BASE_TREE}/v1/game/tree/fairyland/hearts/random/take",
                  {"id": "0"}),
            entry("容器爱心", "POST",
                  f"{checkin_mod.BASE_TREE}/v1/game/tree/fairyland/hearts/vessel/take",
                  {"type": "2", "by_ad": "（看广告则 1）"}),
            entry("施肥（每锅一次）", "POST", f"{checkin_mod.BASE_TREE}/v2/game/tree/ad/view",
                  {"play_id": "（当前时间）", "ad_plat": "4"}),
        ]
        preview.expected = [
            "树的浇水/晒太阳状态更新，爱心进账，肥料次数减少",
            "每一步单独成败，某一步失败不影响后面的（结果逐条记在页面表格里）",
        ]
    if not state:
        preview.notes.append("本机还没有打卡状态 —— 这一轮结束后会把月历 / 纪念日落盘，"
                             "之后打开看板就有一份可看的记录")
    return preview


def _run_checkin(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行入口：调 `checkin_lover` 的那一轮（它自己发包、自己落盘），结果转成 Outcome。"""
    outcome = Outcome(action=preview.action)
    action_id = str(preview.action.get("id") or "")
    token = ctx.token or None
    try:
        if action_id == "checkin.daily":
            result = checkin_mod.daily_round(token)
        elif action_id == "checkin.refresh":
            result = checkin_mod.collect(token)
        else:
            result = checkin_mod.daily_round(token, punch=False, tree=True)
    except checkin_mod.CheckinError as error:
        outcome.errors.append(str(error))
        return outcome
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    for line in result.get("lines") or []:
        _emit(sink, line)
    outcome.sent = int(result.get("sent") or 0)
    outcome.lines = list(result.get("lines") or [])
    outcome.errors = list(result.get("errors") or [])
    outcome.ok = bool(result.get("ok"))
    return outcome


def _prepare_farm_signin(action: dict, ctx: Context) -> Preview:
    """「农场 · 每日签到」预演 —— 不发包，但签名 / ts / body 都是**真算**的。

    与上面三条小程序动作最大的不同：这条带 `sig`（MD5 + 8 字节前缀/后缀常量），
    算法在本地（`lover_sig.py`）—— 所以预演给出的 body 与将要发出的**逐字节一致**，
    只把 access_token 打码。这也是它能脱离模拟器 / App 的原因。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fsig.state_of()
    signed = fsig.signed_today(segment)
    if segment:
        preview.lines.append(
            f"上次签到（{segment.get('updated_at') or '—'}，服务端 today "
            f"{segment.get('today') or '—'}）：{'今天已签' if signed else '今天还没签'} ｜ "
            f"我连签 {segment.get('lasting_days', 0)} 天 ｜ "
            f"对方 {segment.get('lover_lasting_days', 0)} 天")
    if signed:
        preview.notes.append(
            "本机记录说今天已经签过 —— 再发只会把最新记录读回来（服务端按天记一次），"
            "不会重复加天数。若在 App 里也签过，正好用它把本机对齐。")
    else:
        preview.notes.append("服务端按「天」记一次：重复点不会多给奖励，也不会把连签刷高。")
    try:
        preview.requests = [fsig.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:                 # 取不到凭证：预演阶段就说清楚
        preview.problems.append(str(error).strip())
        return preview
    preview.expected = [
        "今天那条记成已签到（complete=1），连签 +1",
        "拿到 8 天双人记录 / 我的与对方连签 / 最长连签 / 补签卡",
        "结果落进 checkin_state.json 的 farm_signin 段，打卡页下次打开就有这一块",
    ]
    preview.notes.append("这一条走农场 sig 链路（sweet.api + MD5 签名），"
                         "与「每日想你 / 爱情树」的小程序链路（mp / tree，无 sig）不是同一套接口。")
    return preview


def _run_farm_signin(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行农场签到：一条 POST + 落盘，结果转成 Outcome。"""
    outcome = Outcome(action=preview.action)
    try:
        result = fsig.signin_and_save(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                                      use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("sent") or 0)
    _emit(sink, ("✔ " if result.get("status") == "success" else "✗ ")
          + str(result.get("message") or ""))
    data = result.get("data") or {}
    if data:
        _emit(sink, f"  我连签 {data.get('lasting_days', 0)} 天 ｜ "
                    f"对方 {data.get('lover_lasting_days', 0)} 天 ｜ "
                    f"补签卡 {data.get('card_count', 0)}/{data.get('lover_card_count', 0)}")
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") == "success":
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "签到失败"))
    return outcome


def _prepare_farm_giftbox(action: dict, ctx: Context) -> Preview:
    """「农场 · 自动开宝箱」预演 —— 不发包，展示判据 + 上次看到的箱子。

    ⚠ 预演**不拉全景**（那是 97KB 的请求，预演阶段一律不联网）：
    真正的「有没有宝箱」在执行的第一步才查。这里给的是上次落盘的快照，
    以及这次会怎么判、什么时候停。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fgb.state_of()
    box = (segment.get("box") or {}) if segment else {}
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + fgb.describe(segment))
    else:
        preview.lines.append("还没查过宝箱 —— 执行时会先拉一次全景（只读）再决定开不开")

    preview.notes.append(
        "判据：`/v1/game/farm/panorama` 的 `msg_type=2.gift_box`。")
    preview.notes.append(
        "· 没有 `gift_box` / 为 null → 场上没箱子，一条请求都不发；")
    preview.notes.append(
        "· `cost_rainbow_coin = 0` → 免费，自动开（`giftbox/open` 带 `rainbow_coin=0`）；")
    preview.notes.append(
        "· `cost_rainbow_coin > 0` → **立刻停**，绝不花彩虹币（连尝试都不发）。")
    preview.notes.append(
        "`box_id` 只是序号（实测每开一个 +1），不是「有没有」的判据。")
    if box.get("present") and not box.get("free"):
        preview.problems.append(
            f"上次看到的箱子要 {box.get('cost')} 个彩虹币 —— 这次执行大概率什么都不开，"
            "只把状态刷新一遍")
    preview.expected = [
        "第一步先拉一条只读 panorama，拿 `msg_type=2.gift_box`",
        "免费就开（0~6 条 giftbox/open，全部 rainbow_coin=0），收费立刻停",
        "结果落进 checkin_state.json 的 farm_giftbox 段，打卡页只读它",
    ]
    try:
        preview.requests = [fgb.preview_panorama_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:                 # 取不到凭证：预演阶段就说清楚
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_giftbox(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉全景判断 → 只开免费箱 → 收费即停。"""
    outcome = Outcome(action=preview.action)
    try:
        result = fgb.auto_open(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("checks") or 0) + int(result.get("opened") or 0)
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("opens") or []:
        _emit(sink, f"  · box_id={one.get('box_id')} → +{one.get('exp', 0)} 经验")
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "开宝箱失败"))
    return outcome


def _prepare_farm_ad(action: dict, ctx: Context) -> Preview:
    """「农场 · 领广告奖励」预演 —— 不发包，讲清判据与边界。

    ⚠ 预演**不拉全景**：真正还剩几次在执行第一步才查。这里给上次落盘的快照
    和这次会怎么判、什么时候停。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = far.state_of()
    # 与卡片 / 操作行 / 总览同一口径（`lefts_now` → 领完余量），别单读 `lefts_after`
    lefts = far.lefts_of(segment) if segment else {}
    stamp = (segment.get("lefts_at") or segment.get("checked_at") or "—") if segment else "—"
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + far.describe(segment))
    else:
        preview.lines.append("还没查过广告次数 —— 执行时会先拉一次全景（只读）再决定领几次")

    preview.notes.append(
        "判据：`/v1/game/farm/panorama` 的 `msg_type=172.ad_leftcounts`（只读一次就全知道）。")
    preview.notes.append(
        "· `ad_video_left_count` → `/v1/game/farm/ad-video/view`（随机：彩虹币 / 仓库物品）；")
    preview.notes.append(
        "· `ad_obtain_accelerate_energy_count` → `/v1/game/farm/ad-video/obtain/accEnergy`（体力 +60）。")
    preview.notes.append(
        "其余五类（作物 / 动物 / 工厂加速、订单板、刷新）要带具体目标 id，本动作不碰。")
    preview.notes.append(
        "⚠ 实测服务端**不校验 play_id**：随手编的 6 位数一样 `result=1` 发奖，"
        "`accEnergy` 的 play_id 客户端本来就是自己拼的（6 位随机 + 13 位毫秒）。"
        "所以这是「跳过广告直接领奖」—— 次数与奖励仍在服务端留痕，别当零风险。")
    if lefts:
        view = lefts.get("ad_video_left_count")
        energy = lefts.get("ad_obtain_accelerate_energy_count")
        preview.lines.append(f"按最近一次读到的次数（{stamp}）："
                             f"随机奖励 {view if view is not None else '?'} 次 ｜ "
                             f"体力 {energy if energy is not None else '?'} 次")
        if not view and not energy:
            preview.problems.append("最近一次读到的次数里两类都是 0 —— "
                                    "这次执行大概率什么都不领，只刷新次数")
    preview.expected = [
        "第一步先拉一条只读 panorama，读 `msg_type=172.ad_leftcounts`",
        "次数为 0 的那类**一条请求都不发**（不做无意义试探）",
        "逐条领：随机奖励 ≤ 剩余次数，随后体力 ≤ 剩余次数；遇 20150 立即停",
        "结果落进 checkin_state.json 的 farm_ad 段，打卡页只读它",
    ]
    try:
        preview.requests = [far.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:                 # 取不到凭证：预演阶段就说清楚
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_ad(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉次数 → 逐条领随机奖励与体力 → 20150 停。"""
    outcome = Outcome(action=preview.action)
    try:
        result = far.auto_claim(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                                use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1 + int(result.get("claimed") or 0)      # 1 条只读 panorama + 每次领奖一条
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("views") or []:
        _emit(sink, f"  · 随机奖励 play_id={one.get('play_id')} → {one.get('text')}")
    if result.get("energies"):
        _emit(sink, f"  · 体力 +60 × {len(result['energies'])} 次")
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "领广告奖励失败"))
    return outcome


def _prepare_farm_nest(action: dict, ctx: Context) -> Preview:
    """「农场 · 鸟巢自动收获」预演 —— 不发包，只列第一步那条只读 nestlist。

    后面几条 collect 取决于实时拉回来的 `currCount`，预演阶段不知道，**不编造**。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fnest.state_of()
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + fnest.describe(segment))
        ready = [n for n in segment.get("nests") or [] if n.get("ready")]
        if ready:
            preview.lines.append("上次快照里这几巢有存量：" + "、".join(
                f"{n.get('item_id')}（{n.get('count')}/{n.get('limit')}）" for n in ready))
    else:
        preview.lines.append("还没查过鸟巢 —— 执行时会先拉一次 nestlist（只读）再决定收哪几巢")

    preview.notes.append(
        "判据：`/v1/game/farm/gardennest/nestlist` 的 `nestList[]`，"
        "每巢给出 `status` / `currCount` / `limitCount` / `flySpeed` / `flyStartTime`。")
    preview.notes.append(
        "· `status=0` 飞行中（在攒，`currCount=0` 时没东西可收）；"
        "`status=1` 已满；`status=2` 空巢（没放鸟，永远不产）。")
    preview.notes.append(
        "本动作收 `currCount>0` 的巢，**不等满** —— 满额往往要几十分钟，"
        "先收走能让巢重新开始攒；收完服务端会在响应里回新的全量 `nestList`，不再多拉一次。")
    preview.notes.append(
        "空巢和飞行中没产出的巢，一个请求都不发。")
    preview.expected = [
        "第一步拉一条只读 nestlist，读每个巢的 currCount",
        "currCount=0 的巢（含全部空巢）**一条请求都不发**",
        "currCount>0 的巢逐个 collect，最多 DEFAULT_MAX_NESTS 个，各自成败",
        "结果落进 checkin_state.json 的 farm_nest 段，「鸟巢」页只读它",
    ]
    try:
        preview.requests = [fnest.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:                 # 取不到凭证：预演阶段就说清楚
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_nest(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉 nestlist → 逐巢 collect（有几件收几件）。"""
    outcome = Outcome(action=preview.action)
    try:
        result = fnest.auto_collect(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                                    use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1 + int(result.get("collected") or 0)    # 1 条只读 nestlist + 每巢一条
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("opens") or []:
        _emit(sink, f"  · 巢 {one.get('item_id')} 收 {one.get('count')} 件"
                    + (f"（预期 {one['expect']}）" if one.get("expect") is not None else ""))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "鸟巢收获失败"))
    return outcome


def _prepare_farm_market(action: dict, ctx: Context) -> Preview:
    """「农场 · 市场」预演 —— 不发包，只列第一步那条只读 market/query。

    后面读余额（panorama）、买几格、买哪几格，取决于**执行那一刻**的货架与余额，
    预演阶段不知道，**不编造**。名单与下限是本地文件，可以照实列出来。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fmkt.state_of()
    watch = fmkt.load_watch()
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + fmkt.describe(segment))
        live = [item for item in (segment.get("items") or []) if not item.get("sold_out")]
        if live:
            preview.lines.append("上次货架：" + "、".join(
                f"{item['name']}×{item['count']}（{item['coin']} 币）" for item in live))
    else:
        preview.lines.append("还没查过市场 —— 执行时会先拉一次 market/query（只读）")
    preview.lines.append(
        f"名单 {'开' if watch.get('enabled') else '关'}｜{len(watch.get('items') or [])} 种｜"
        f"金币下限 {watch.get('min_gold_keep')}"
        + ("（不限）" if not watch.get("min_gold_keep") else ""))
    if watch.get("items"):
        preview.lines.append("名单顺序 = 优先级：" + " → ".join(
            (entry.get("name") or str(entry["item_id"]))
            + (f"（≤{entry['max_coin']} 币）" if entry.get("max_coin") else "")
            for entry in watch["items"]))
    else:
        preview.lines.append("名单是空的 —— 这次只会刷新货架，一格都不会买")

    preview.notes.append(
        "刷新时间来自服务端：`market/query` 的 `next_refresh_time`（37097 查询时回 "
        "`1792422000000` = 当天 23:00 整；买完再查这个值不变 → 是全局固定刷新点）。"
        "**不猜周期**，到点之后才查。")
    preview.notes.append(
        "· `buy` 的参数 `id` 是**货架槽位号**（1~5），不是 `item_id`；"
        "`coin` 是那一格的**总价**：37183 买 3 件大豆 `coin=9`、`gold_cost=9`，不是单价 9。")
    preview.notes.append(
        "执行顺序：market/query（只读）→ panorama（只读，读 `msg_type=2.gold_coin`）"
        "→ 逐格 market/buy。名单关着 / 空 / 名单物品都不在货架 / 读不到余额，"
        "则**一条购买请求都不发**。")
    preview.notes.append(
        "预算按「当前余额 − 已花」一格一格扣，不是拿总余额给每格各判一次；"
        "买完余额将低于金币下限的格子直接跳过。")
    preview.expected = [
        "先拉一条只读 market/query，读货架与 next_refresh_time",
        "名单里有在售物品时，再拉一条只读 panorama 读金币余额",
        "按名单顺序逐格 market/buy（`id=槽位号`），各自成败，最多 5 格",
        "结果落进 checkin_state.json 的 farm_market 段，「市场」页只读它",
    ]
    try:
        preview.requests = [fmkt.preview_query_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_market(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：查货架 → 读余额 → 按名单逐格买（金币下限兜底）。"""
    outcome = Outcome(action=preview.action)
    try:
        result = fmkt.auto_buy(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("sent") or 0)
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("buys") or []:
        _emit(sink, f"  · 槽位 {one.get('slot')}｜{one.get('name')}×{one.get('count')}"
                    f"｜花 {one.get('gold_cost')} 金币")
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "市场购买失败"))
    return outcome


def _prepare_farm_market_keep(action: dict, ctx: Context) -> Preview:
    """市场名单的「金币下限」—— **纯本地写**（不发包，静默保存）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fmkt.load_watch()
    raw = sp.num(params.get("min_gold_keep"))
    if raw is None:
        preview.problems.append("金币下限没给数值")
        return preview
    value = max(0, int(raw))
    preview.local = True
    preview.targets = {"mode": "keep", "min_gold_keep": value}
    preview.lines.append(f"金币下限：{watch.get('min_gold_keep')} → {value}"
                         + ("（不限）" if value == 0 else "（买完余额低于它就不买）"))
    preview.expected = [
        "只写本号 market_watch.json（不发包）",
        "预算按「余额 − 已花」逐格扣；扣完会低于下限的格子直接跳过",
    ]
    return preview


def _prepare_farm_market_watch(action: dict, ctx: Context) -> Preview:
    """市场名单的「加入 / 移出」—— **纯本地写**（不发包，静默保存）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fmkt.load_watch()
    item_id = sp.num(params.get("item_id"))
    op = str(params.get("op") or "add").strip().lower()
    if item_id is None:
        preview.problems.append("没有选物品（货架为空时先点一次「查市场」）")
        return preview
    ids = [entry["item_id"] for entry in watch.get("items") or []]
    name = fmkt.item_label(item_id)
    if op == "remove":
        if item_id not in ids:
            preview.problems.append(f"{name} 本来就不在名单里")
            return preview
        preview.lines.append(f"从名单移出：{name}（{item_id}）")
    else:
        if item_id in ids:
            preview.problems.append(f"{name} 已经在名单里了（名单顺序 = 优先级）")
            return preview
        preview.lines.append(f"加入名单：{name}（{item_id}）→ 排在第 {len(ids) + 1} 位")
    preview.local = True
    preview.targets = {"mode": "watch", "op": op, "item_id": int(item_id)}
    preview.expected = [
        "只写本号 market_watch.json（不发包、不动游戏里的任何东西）",
        "下一轮市场刷新后，名单里的物品才会被自动买",
    ]
    return preview


def _run_farm_market_watch(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行本地写：改名单 / 改金币下限（毫秒级，无网络）。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    watch = fmkt.load_watch()
    items = [dict(entry) for entry in watch.get("items") or []]
    mode = plan.get("mode")
    if mode == "keep":
        watch["min_gold_keep"] = int(plan.get("min_gold_keep") or 0)
        saved = fmkt.save_watch(watch)
        outcome.lines.append(f"已保存：金币下限 {saved['min_gold_keep']}"
                             + ("（不限）" if not saved["min_gold_keep"] else ""))
    elif mode == "watch":
        item_id = int(plan.get("item_id"))
        if plan.get("op") == "remove":
            items = [entry for entry in items if entry["item_id"] != item_id]
            word = "移出"
        else:
            items.append({"item_id": item_id, "name": fmkt.item_label(item_id),
                          "max_coin": 0})
            word = "加入"
        watch["items"] = items
        saved = fmkt.save_watch(watch)
        outcome.lines.append(f"已{word}名单：{fmkt.item_label(item_id)}"
                             f"（现在 {len(saved['items'])} 种）")
    else:
        outcome.errors.append(f"不认识的市场名单操作：{mode}")
        return outcome
    outcome.ok = True
    return outcome


def _prepare_farm_npc(action: dict, ctx: Context) -> Preview:
    """「农场 · 小动物找物品」预演 —— 不发包，只列第一步那条只读 panorama。

    完成 / 取消几条、分别哪一单，取决于**执行那一刻**的到场状态与仓库库存，
    预演阶段不知道，**不编造**。名单是本地文件，可以照实列出来。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fnpc.state_of()
    watch = fnpc.load_watch()
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + fnpc.describe(segment))
        orders = segment.get("orders") or []
        arrived = [one for one in orders if one.get("arrived")]
        waiting = [one for one in orders if not one.get("arrived")]
        if arrived:
            preview.lines.append("上次快照里已到场（可操作）：" + "、".join(
                f"槽{one['slot']} {one['item_text']}（{one['coin']} 金币）"
                for one in arrived))
        if waiting:
            preview.lines.append("还在路上（complete/refuse 都会回 20095）：" + "、".join(
                f"槽{one['slot']} {one['wait_text']}" for one in waiting))
    else:
        preview.lines.append("还没查过小动物订单 —— 执行时会先拉一次全景（只读）")

    preview.lines.append(
        f"名单 {'开' if watch.get('enabled') else '关'}｜{len(watch.get('items') or [])} 种｜"
        + fnpc.MATCH_LABELS.get(watch.get("mode"), watch.get("mode")))
    if watch.get("items"):
        preview.lines.append("名单：" + " → ".join(
            fnpc.item_label(entry["item_id"]) for entry in watch["items"]))
    else:
        preview.lines.append("名单是空的 —— 这次只会读订单池，一单都不动")

    preview.notes.append(
        "订单池**不额外发查询**：就在全景 `panorama` 的 `messages[2]`"
        "（`msg_type=16.orders`）；仓库库存取同一份全景的 `msg_type=3`。")
    preview.notes.append(
        "· `appear_left_time` 是**还有多久到场**：`>0` 小动物还在路上，"
        "complete / refuse 都回 `20095`（实测两单都这样）；`<=0` 才可交付。"
        "客户端 `NPCManager.tick()` 到点才 `initNPC` 把小动物放到场上。")
    preview.notes.append(
        "· `coin` 是这一单的金币奖励（以响应 `msg_type=103.gold_inc` 为准），"
        "`items` 是它要的货；完成时 `msg_type=102.items_cost` 是实际扣掉的库存。")
    preview.notes.append(
        "完成 / 取消后服务端**立刻补一单**到同槽位（回执 `msg_type=17/18` 带回），"
        "一轮只处理开局快照，新补的单留到下一轮 —— 不追新单，避免自己滚成循环。")
    preview.notes.append(
        "缺货就在本地拦下（`rainbow_coin` 恒为 `0`，与抓包逐字节一致），"
        "**绝不花彩虹币补齐**；名单外但还没到场的单也不删，等它到场再判。")
    preview.expected = [
        "先拉一条只读 panorama，读 `msg_type=16` 订单池与 `msg_type=3` 库存",
        "只处理已到场（`appear_left_time<=0`）的单：未到场的进「等小动物」",
        "名单内 + 库存够 → `npc/order/complete`（rainbow_coin=0）；库存不够 → 留着等收货",
        "名单外 → `npc/order/refuse` 腾槽",
        "结果落进 checkin_state.json 的 farm_npc 段，「小动物」页只读它",
    ]
    try:
        preview.requests = [fnpc.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:                 # 取不到凭证：预演阶段就说清楚
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_npc(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉全景 → 按名单完成 / 取消已到场的单。"""
    outcome = Outcome(action=preview.action)
    try:
        result = fnpc.auto_run(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    done = len(result.get("completed") or []) + len(result.get("refused") or [])
    outcome.sent = 1 + done                     # 1 条只读全景 + 每单一条
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("completed") or []:
        _emit(sink, f"  ✔ 完成 槽 {one.get('slot')}｜{one.get('item_text')}"
                    f"｜+{one.get('gold_inc') or 0} 金币 +{one.get('exp_inc') or 0} 经验")
    for one in result.get("refused") or []:
        _emit(sink, f"  ✘ 取消 槽 {one.get('slot')}｜{one.get('item_text')}"
                    f"｜{one.get('why')}")
    for one in result.get("skips") or []:
        _emit(sink, f"  · 留着 槽 {one['order'].get('slot')}"
                    f"｜{one['order'].get('item_text')}｜{one.get('reason')}")
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "小动物订单操作失败"))
    return outcome


def _prepare_farm_npc_watch(action: dict, ctx: Context) -> Preview:
    """小动物订单名单的「加入 / 移出」—— **纯本地写**（不发包，静默保存）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fnpc.load_watch()
    item_id = sp.num(params.get("item_id"))
    op = str(params.get("op") or "add").strip().lower()
    if item_id is None:
        preview.problems.append("没有选物品（先点一次「查订单」拿到池里的物品）")
        return preview
    ids = [entry["item_id"] for entry in watch.get("items") or []]
    name = fnpc.item_label(item_id)
    if op == "remove":
        if item_id not in ids:
            preview.problems.append(f"{name} 本来就不在名单里")
            return preview
        preview.lines.append(f"从名单移出：{name}（{int(item_id)}）")
    else:
        if item_id in ids:
            preview.problems.append(f"{name} 已经在名单里了")
            return preview
        preview.lines.append(f"加入名单：{name}（{int(item_id)}）"
                             f"→ 排在第 {len(ids) + 1} 位")
    preview.local = True
    preview.targets = {"mode": "watch", "op": op, "item_id": int(item_id)}
    preview.expected = [
        "只写本号 npc_order_watch.json（不发包、不动游戏里的任何东西）",
        "下一轮刷新时：名单里的单完成、名单外的单取消",
    ]
    return preview


def _run_farm_npc_watch(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行本地写：改小动物订单名单（毫秒级，无网络）。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    watch = fnpc.load_watch()
    items = [dict(entry) for entry in watch.get("items") or []]
    if plan.get("mode") != "watch":
        outcome.errors.append(f"不认识的小动物名单操作：{plan.get('mode')}")
        return outcome
    item_id = int(plan.get("item_id"))
    if plan.get("op") == "remove":
        items = [entry for entry in items if entry["item_id"] != item_id]
        word = "移出"
    else:
        items.append({"item_id": item_id, "name": fnpc.item_name(item_id)})
        word = "加入"
    watch["items"] = items
    saved = fnpc.save_watch(watch)
    outcome.lines.append(f"已{word}名单：{fnpc.item_label(item_id)}"
                         f"（现在 {len(saved['items'])} 种）")
    outcome.ok = True
    return outcome


def _train_target(action: dict, ctx: Context) -> tuple[dict | None, dict | None, dict]:
    """按 `(train_item_id, slot)` 从库快照里找回那一节车厢 → `(train, box, snap)`。

    找不到时返回 `(None/可能拿到 train, None, snap)` —— 由调用方决定说什么。
    """
    snap = _train_snapshot(ctx)
    params = dict((action or {}).get("params") or {})
    train_id = sp.num(params.get("train_item_id"))
    slot = sp.num(params.get("slot"))
    if train_id is None or slot is None:
        return None, None, snap
    train = next((one for one in snap["trains"]
                  if int(one["train_item_id"]) == int(train_id)), None)
    box = next((one for one in (train or {}).get("boxes") or []
                if int(one["slot"]) == int(slot)), None)
    return train, box, snap


def _prepare_train_load(action: dict, ctx: Context) -> Preview:
    """「装这一节车厢」预演 —— 只读库快照 + 本地判据，**不发包**。"""
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    train, box, snap = _train_target(action, ctx)
    if not snap["trains"]:
        preview.problems.append("库里没有列车数据 —— 先点「⟳ 获取最新数据」拉一次全景"
                                "（`msg_type=127.train_list`）")
        return preview
    if train is None or box is None:
        preview.problems.append("当前快照里找不到这一节车厢（可能刚装了 / 换了需求）"
                                "—— 先刷新一次")
        return preview
    have = int(snap["stock"].get(box["item_id"]) or 0)
    need = int(box["count"] or 0)
    preview.lines.append(f"目标：列车 {train['train_item_id']} 车厢 {box['slot']}｜"
                         f"{ftr.item_name(box['item_id'])}×{need}（库存 {have}）")
    if not train.get("is_unlock"):
        preview.problems.append(f"列车还没解锁（Lv{train.get('unlock_level')}）")
    if int(train.get("train_status") or 0) != 0:
        preview.problems.append(
            "列车" + TRAIN_STATUS_LABELS.get(int(train.get("train_status") or 0), "状态未知")
            + "，装了也没用（只有「未装满」才能装）")
    if int(box.get("box_status") or 0) != 0:
        preview.problems.append("这一节不是「未装箱」（"
                                + TRAIN_BOX_LABELS.get(int(box.get("box_status") or 0), "？")
                                + "）")
    if have < need:
        preview.problems.append(f"库存 {have}/{need}，还差 {need - have} 件 —— "
                                "缺货不发（服务端会回 20121「物品不足」）")
    if preview.problems:
        return preview
    preview.lines.append("将发：1 条 `train/containerize`（rainbow_coin=0）")
    preview.expected = [
        "这一节变成「已装箱」（`box_status=0 → 1`），仓库扣掉需求的件数",
        "**一条写请求**，不重试；被拒就原样不动（不会花彩虹币补齐）",
    ]
    preview.targets = {"mode": "train_load", "train_item_id": int(train["train_item_id"]),
                       "slot": int(box["slot"]), "item_id": int(box["item_id"]),
                       "count": need, "farm_id": snap["farm_id"]}
    try:
        preview.requests = [ftr.preview_load(train["train_item_id"], box["slot"],
                                             snap["farm_id"], ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_train_load(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行单节装箱：`load_once` → 回写这一节为「已装箱」。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "train_load":
        outcome.errors.append(f"不认识的火车操作：{plan.get('mode')}")
        return outcome
    try:
        result = ftr.load_once(plan["train_item_id"], plan["slot"], plan.get("farm_id") or "",
                               ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1
    ok = result.get("status") == "success"
    _emit(sink, ("✔ " if ok else "✗ ") + f"装箱 列车 {plan['train_item_id']} "
                                         f"车厢 {plan['slot']}｜{result.get('message') or ''}")
    if ok and getattr(ctx, "store", None) is not None:
        try:
            ctx.store.update_row(
                "farm_train_box",
                {"train_item_id": plan["train_item_id"], "slot": plan["slot"]},
                {"box_status": 1}, endpoint=ftr.PATH_LOAD, status="applied",
                note="手动单节装箱")
            _emit(sink, "   回写：这一节 → 已装箱")
        except SystemExit as error:          # 库里没有这一行（旧快照）：不影响发包结果
            _emit(sink, f"   · 未回写：{error}")
    outcome.lines = [str(result.get("message") or "")]
    if ok:
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "装箱失败"))
    return outcome


def _prepare_train_collect(action: dict, ctx: Context) -> Preview:
    """「领这一节车厢的奖励」预演 —— 只读库快照，**不发包**。"""
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    train, box, snap = _train_target(action, ctx)
    if not snap["trains"]:
        preview.problems.append("库里没有列车数据 —— 先点「⟳ 获取最新数据」拉一次全景")
        return preview
    if train is None or box is None:
        preview.problems.append("当前快照里找不到这一节车厢 —— 先刷新一次")
        return preview
    preview.lines.append(f"目标：列车 {train['train_item_id']} 车厢 {box['slot']}｜"
                         f"{ftr.item_name(box['item_id'])}×{box['count']}")
    if int(box.get("box_status") or 0) != 2:
        preview.problems.append("这一节不是「可领奖」（"
                                + TRAIN_BOX_LABELS.get(int(box.get("box_status") or 0), "？")
                                + "）—— 只有 `box_status=2` 才能领")
        return preview
    preview.lines.append(f"将发：1 条 `train/collect`（slots={train['train_item_id']}:{box['slot']}）"
                         f"，约 +{box.get('coin') or 0} 金币 +{box.get('exp') or 0} 经验")
    preview.expected = [
        "这一节换成新需求（服务端回执 `msg_type=127` 就是那份新状态），本地按回执回写",
        "**一条写请求**，不重试",
    ]
    preview.targets = {"mode": "train_collect", "train_item_id": int(train["train_item_id"]),
                       "slot": int(box["slot"])}
    try:
        preview.requests = [ftr.preview_collect(train["train_item_id"], box["slot"],
                                               ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_train_collect(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行单节领奖：`collect_once` → 按回执把这一列的车厢状态回写进库。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "train_collect":
        outcome.errors.append(f"不认识的火车操作：{plan.get('mode')}")
        return outcome
    try:
        result = ftr.collect_once(plan["train_item_id"], [plan["slot"]], ctx.token,
                                  fv=ctx.fv, timeout=ctx.timeout,
                                  use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1
    ok = result.get("status") == "success"
    _emit(sink, ("✔ " if ok else "✗ ") + f"领奖 列车 {plan['train_item_id']} "
                                         f"车厢 {plan['slot']}｜{result.get('message') or ''}")
    for item in result.get("items") or []:
        _emit(sink, f"  + {ftr.item_name(item.get('item_id'))}×{item.get('count')}")
    if ok and getattr(ctx, "store", None) is not None:
        store = ctx.store
        fresh = next((one for one in result.get("trains") or []
                      if int(one.get("train_item_id") or 0) == int(plan["train_item_id"])), None)
        for box in (fresh or {}).get("boxes") or []:
            try:
                store.update_row(
                    "farm_train_box",
                    {"train_item_id": plan["train_item_id"], "slot": int(box.get("slot") or 0)},
                    {"item_id": box.get("item_id"), "count": box.get("count"),
                     "box_status": box.get("box_status"), "coin": box.get("coin"),
                     "exp": box.get("exp")},
                    endpoint=ftr.PATH_COLLECT, status="applied",
                    note="手动单节领奖（按回执 msg_type=127 回写）")
            except SystemExit:               # 库里没有这一行：跳过，别让回写挡住结果
                continue
        if fresh:
            _emit(sink, "   回写：这一列的车厢已按回执更新（服务端换了新需求）")
    outcome.lines = [str(result.get("message") or "")]
    if ok:
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "领取失败"))
    return outcome


def _prepare_farm_train(action: dict, ctx: Context) -> Preview:
    """「农场 · 火车」预演 —— 不发包，只列第一步那条只读 panorama。

    领几列、装几节、排什么产，取决于**执行那一刻**的车厢状态与库存，
    预演阶段不知道，**不编造**（落盘的上次快照可以照实展示）。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = ftr.state_of()
    watch = ftr.load_watch()
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + ftr.describe(segment))
        for row in ftr.rows(segment=segment):
            slot = f"车厢 {row['slot']}" if row["slot"] else "—"
            preview.lines.append(f"  {row['train']}｜{row['train_status']}｜{slot}｜"
                                 f"{row['item']}×{row['count']}（库存 {row['stock']}）｜"
                                 f"{row['box_status']}｜{row['note']}")
    else:
        preview.lines.append("还没查过火车 —— 执行时会先拉一次全景（只读）")

    preview.lines.append(
        f"总开关 {'开' if watch.get('enabled') else '关'}｜"
        f"自动装箱 {'开' if watch.get('auto_load') else '关'}｜"
        f"缺货排产 {'开' if watch.get('auto_produce') else '关'}｜"
        f"单轮最多 {watch.get('max_loads')} 节")
    if watch.get("items"):
        preview.lines.append("只装名单里的：" + " → ".join(
            ftr.item_label(entry["item_id"]) for entry in watch["items"]))
    else:
        preview.lines.append("名单为空 = 车厢要什么装什么（不限制种类）")

    preview.notes.append(
        "状态来自 `panorama` 的 `messages[23]`（`msg_type=127`），库存取同一份全景的 "
        "`msg_type=3` —— 一轮只有 **1 条只读请求**。")
    preview.notes.append(
        "· 车厢状态（客户端 `TRAIN_BOX_STATUS`）：0 = 未装箱、1 = 已装箱、2 = 可领奖；"
        "列车状态（`TRAIN_STATUS`）：0 = 未装满、1 = 已发车、2 = 等待取货。")
    preview.notes.append(
        "· 领奖：一列一条 `train/collect`，`slots=700201:2,700201:3`（客户端就是这样拼的，"
        "38053~38055 三次手点可合成一次）。抓包三条 sig 已 1:1 复现。")
    preview.notes.append(
        "· 装箱：`train/containerize`（`containerized_farm_id` / `slot` / "
        "`rainbow_coin=0` / `train_item_id`）。**没有抓包**，参数取自客户端 bundle；"
        "22:45 真发过一次缺货请求，服务端回 `20121 物品不足` —— 说明参数结构正确。"
        "缺货一律本地拦下，绝不花彩虹币补齐。")
    preview.notes.append(
        "· 领过奖的列车本轮**不再装箱**：38055 那条抓包显示，领完最后一节后服务端会"
        "立刻给整列换一单新需求（`box_status` 全回 0），拿旧快照装会发错。")
    preview.notes.append(
        "· 缺货排产走 `store_policy.plan_production(demand_cap=\"demand\")`："
        "**这一轮的上限临时取车厢需求量**（单节要 6 件、物品上限填 2 也照样排到 6），"
        "否则永远凑不满那一节；日常补货仍按你设的上限，不受影响。")
    preview.expected = [
        "先拉一条只读 panorama，读 `msg_type=127` 火车与 `msg_type=3` 库存",
        "`box_status=2` 的车厢 → 每列一条 `train/collect`（多节一次传）",
        "`train_status=0` + `box_status=0` + 库存够 → `train/containerize`（逐节）",
        "装完仍缺 → 按车厢缺口排产 / 补种（工厂一锅一条、地块一批一条）",
        "结果落进 checkin_state.json 的 farm_train 段，「火车」页只读它",
    ]
    try:
        preview.requests = [ftr.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_train(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉全景 → 领奖 → 装箱 → 缺货排产。"""
    outcome = Outcome(action=preview.action)
    try:
        result = ftr.auto_run(ctx.token, fv=ctx.fv, store=ctx.store,
                              timeout=ctx.timeout, use_proxy=ctx.use_proxy)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("sent") or 0)
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("collects") or []:
        _emit(sink, f"  ✔ 领奖 {one.get('slots')}｜约 +{one.get('coin') or 0} 金币"
                    f" +{one.get('exp') or 0} 经验")
    for one in result.get("loads") or []:
        _emit(sink, f"  ✔ 装箱 {one.get('train_item_id')} 车厢 {one.get('slot')}"
                    f"｜{one.get('name')}×{one.get('count')}")
    for line in (result.get("production") or {}).get("notes") or []:
        _emit(sink, f"  · {line}")
    for error in (result.get("production") or {}).get("errors") or []:
        _emit(sink, f"  ✗ {error}")
        outcome.errors.append(str(error))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "火车操作失败"))
    return outcome


def _prepare_farm_train_watch(action: dict, ctx: Context) -> Preview:
    """火车装箱名单的「加入 / 移出」—— **纯本地写**（不发包，静默保存）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = ftr.load_watch()
    item_id = sp.num(params.get("item_id"))
    op = str(params.get("op") or "add").strip().lower()
    if item_id is None:
        preview.problems.append("没有选物品（先点一次「查火车」拿到车厢需求）")
        return preview
    ids = [entry["item_id"] for entry in watch.get("items") or []]
    name = ftr.item_label(item_id)
    if op == "remove":
        if item_id not in ids:
            preview.problems.append(f"{name} 本来就不在名单里")
            return preview
        preview.lines.append(f"从名单移出：{name}")
        if len(ids) == 1:
            preview.lines.append("移出后名单变空 = 恢复「车厢要什么装什么」")
    else:
        if item_id in ids:
            preview.problems.append(f"{name} 已经在名单里了")
            return preview
        preview.lines.append(f"加入名单：{name}（现在只装名单里的物品）")
    preview.local = True
    preview.targets = {"mode": "watch", "op": op, "item_id": int(item_id)}
    preview.expected = [
        "只写本号 train_watch.json（不发包、不动游戏里的任何东西）",
        "名单空 = 不限制；非空 = 只装名单里的物品",
    ]
    return preview


def _run_farm_train_watch(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行本地写：改火车装箱名单（毫秒级，无网络）。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "watch":
        outcome.errors.append(f"不认识的火车名单操作：{plan.get('mode')}")
        return outcome
    watch = ftr.load_watch()
    items = [dict(entry) for entry in watch.get("items") or []]
    item_id = int(plan.get("item_id"))
    if plan.get("op") == "remove":
        items = [entry for entry in items if entry["item_id"] != item_id]
        word = "移出"
    else:
        items.append({"item_id": item_id, "name": ftr.item_name(item_id)})
        word = "加入"
    watch["items"] = items
    saved = ftr.save_watch(watch)
    outcome.lines.append(f"已{word}名单：{ftr.item_label(item_id)}"
                         + (f"（现在 {len(saved['items'])} 种）" if saved["items"]
                            else "（名单空了 = 不限制种类）"))
    outcome.ok = True
    return outcome


def _prepare_farm_panda(action: dict, ctx: Context) -> Preview:
    """「熊猫侦探社」预演 —— 不发包，只展示上次快照 + 这次会怎么判。

    这一轮会不会 find / buy 取决于执行那一刻的 `msg_type=29`（睡觉剩余、有没有结果），
    预演阶段不编造，只把**判据**和**边界**说清楚。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = fpd.state_of()
    watch = fpd.load_watch()
    if segment:
        preview.lines.append(f"上次查（{segment.get('checked_at') or '—'}）："
                             + fpd.describe(segment))
        info = segment.get("info") or {}
        preview.lines.append(
            f"  雇佣：{'已雇佣（剩 ' + fpd.fmt_duration(info.get('hire_left_ms')) + '）' if info.get('hired') else '未雇佣'}"
            f"｜状态：{'睡觉中（' + fpd.fmt_clock(info.get('wake_at_ms')) + ' 醒）' if info.get('sleeping') else '醒着'}")
        for row in fpd.offer_rows(segment):
            preview.lines.append(f"  报价 {row['index']}：{row['item']}×{row['count']}"
                                 f"｜{row['coin']} 金币（{row['unit']}/件）｜{row['best']}")
    else:
        preview.lines.append("还没查过熊猫侦探社 —— 执行时会先拉一次全景（只读）")
    target = fpd.target_item(watch)
    preview.lines.append(
        f"总开关 {'开' if watch.get('enabled') else '关'}｜"
        f"自动寻找 {'开' if watch.get('auto_find') else '关'}｜"
        f"自动购买 {'开' if watch.get('auto_buy') else '关'}｜"
        f"单档限价 {watch.get('max_coin') or '不限'}")
    preview.lines.append("要找的物品：" + (fpd.item_label(target) if target
                                          else "（名单空 —— 不自动寻找）"))

    preview.notes.append(
        "状态来自 `panorama` 的 `messages[3]`（`msg_type=29`）—— 一轮只有 **1 条只读请求**："
        "`hire_left_time`（剩余雇佣）/ `sleep_left_time`（还要睡多久）/ "
        "`findItemLeftTime`（结果过期时刻，绝对 ms）/ `panda_card_left_count`（雇佣卡）。")
    preview.notes.append(
        "· 判据：`hire_left_time>0` 或 `panda_card_left_count>0` = 已雇佣；"
        "`sleep_left_time>0` = 睡觉中；`findItemLeftTime>now` = 有结果待买（`-2` = 没有）。")
    preview.notes.append(
        "· 2 小时的来历：**不是 find 的冷却，是买完之后小熊猫要睡 2 小时**"
        "（`buy` 回执 `sleep_left_time=7200000`；买完 2 分钟再 find 就是 `20047 正在睡觉`）。"
        "本工具不写死 2 小时，每轮读服务端给的值。")
    preview.notes.append(
        "· 买哪一档：服务端给 x2/x4/x6 多档，各带 `id`；`panda/buy` 的参数是那个 `id`。"
        "这里按 `count` 降序取第一档（**数量最多**），再用 `max_coin` 与金币余额挡一遍 —— "
        "挡完一个不剩就一条都不发。")
    preview.notes.append(
        "· **绝不自动雇佣**：`panda/hire` 花彩虹币（15/60/100），只提供手动入口。")
    preview.expected = [
        "先拉一条只读 panorama，读 `msg_type=29`",
        "没雇佣 / 睡觉中 → 什么都不发，只把状态落盘",
        "有结果 → `panda/buy` 买数量最多那档（`only_id` = 那一档的 id）",
        "没结果 → 按名单目标 `panda/find`，拿到报价再买",
        "买完把睡觉截止时刻记进 farm_panda 段（下一轮按它到点）",
    ]
    try:
        preview.requests = [fpd.preview_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_farm_panda(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉全景 → 判状态 →（有结果）买 /（没结果）找 + 买。"""
    outcome = Outcome(action=preview.action)
    try:
        # 手动按钮 = 明确授权：把名单文件里的「自动化总开关」强制打开再跑，
        # 否则用户关了自动、点这个按钮却什么都不发，会以为是坏的。
        watch = dict(fpd.load_watch(), enabled=True)
        result = fpd.auto_run(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                              use_proxy=ctx.use_proxy, watch=watch)
    except SystemExit as error:                 # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("sent") or 0)
    _emit(sink, ("✔ " if result.get("status") in ("success", "skipped") else "✗ ")
          + str(result.get("message") or ""))
    for one in result.get("offers") or []:
        _emit(sink, f"  · 报价 x{one.get('count')}｜{one.get('coin')} 金币｜id={one.get('id')}")
    for error in result.get("errors") or []:
        outcome.errors.append(str(error))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") in ("success", "skipped"):
        outcome.ok = True
    else:
        outcome.errors.append(str(result.get("message") or "熊猫侦探社操作失败"))
    return outcome


def _prepare_farm_panda_watch(action: dict, ctx: Context) -> Preview:
    """熊猫寻找名单的「设为目标 / 加入 / 移出」—— **纯本地写**（不发包）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fpd.load_watch()
    item_id = sp.num(params.get("item_id"))
    op = str(params.get("op") or "target").strip().lower()
    if item_id is None:
        preview.problems.append("没有选物品（先在「物品」下拉里选一件 —— 那个列表是配表全表）")
        return preview
    ids = [entry["item_id"] for entry in watch.get("items") or []]
    name = fpd.item_label(item_id)
    if op == "remove":
        if item_id not in ids:
            preview.problems.append(f"{name} 本来就不在名单里")
            return preview
        preview.lines.append(f"从名单移出：{name}")
        if len(ids) == 1:
            preview.lines.append("移出后名单变空 = **什么都不找**（找物要花钱，必须有目标）")
    elif op == "add":
        if item_id in ids:
            preview.problems.append(f"{name} 已经在名单里了")
            return preview
        preview.lines.append(f"加入名单：{name}")
    else:
        preview.lines.append(f"设为这一轮要找的物品：{name}"
                             + ("" if item_id in ids else "（同时加入名单）"))
    preview.local = True
    preview.targets = {"mode": "panda_watch", "op": op, "item_id": int(item_id)}
    preview.expected = [
        "只写本号 panda_watch.json（不发包、不动游戏里的任何东西）",
        "名单空 = 不自动寻找；目标决定这一轮 find 哪一件",
    ]
    return preview


def _run_farm_panda_watch(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行本地写：改熊猫寻找名单 / 目标。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "panda_watch":
        outcome.errors.append(f"不认识的熊猫名单操作：{plan.get('mode')}")
        return outcome
    watch = fpd.load_watch()
    items = [dict(entry) for entry in watch.get("items") or []]
    item_id = int(plan.get("item_id"))
    op = plan.get("op")
    if op == "remove":
        items = [entry for entry in items if entry["item_id"] != item_id]
        if watch.get("target_item_id") == item_id:
            watch["target_item_id"] = 0
        word = "移出"
    else:
        if item_id not in {entry["item_id"] for entry in items}:
            items.append({"item_id": item_id, "name": fpd.item_name(item_id)})
        if op == "target":
            watch["target_item_id"] = item_id
        word = "设为目标" if op == "target" else "加入"
    watch["items"] = items
    saved = fpd.save_watch(watch)
    outcome.lines.append(f"已{word}：{fpd.item_label(item_id)}"
                         + (f"（名单 {len(saved['items'])} 种）" if saved["items"]
                            else "（名单空了 = 不自动寻找）"))
    outcome.ok = True
    return outcome


def _prepare_panda_hire(action: dict, ctx: Context) -> Preview:
    """**手动**雇佣熊猫 —— 花彩虹币，必须人点头（自动化里永不调用）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    hire_id = sp.num(params.get("hire_id")) or 1
    cost = fpd.HIRE_COSTS.get(hire_id, 0)
    days = fpd.HIRE_DAYS.get(hire_id, 0)
    segment = fpd.state_of()
    info = segment.get("info") or {}
    preview.lines.append(f"雇佣 {days} 天：`panda/hire` hire_id={hire_id}，"
                         f"**花 {cost} 彩虹币**")
    if info.get("hired"):
        preview.problems.append("现在已经是雇佣状态（还剩 "
                                f"{fpd.fmt_duration(info.get('hire_left_ms'))}）—— "
                                "再雇会叠加时长，确认要多花这笔彩虹币再点")
    preview.notes.append("价格来自客户端 `RedPandaHelpView`：15 / 60 / 100 彩虹币 = "
                         "1 / 5 / 10 天（活动期 ×0.8，以服务端 `rainbow_coin_cost` 为准）。")
    preview.notes.append("⚠ 自动化**永远不会**自己调用雇佣 —— 只有你点这个按钮才会花彩虹币。")
    preview.expected = [f"`panda/hire` 一条请求，扣 {cost} 彩虹币",
                        "回执 msg_type=30 给新的 hire_left_time，落盘到 farm_panda"]
    try:
        preview.requests = [fpd.hire_request(hire_id, ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_panda_hire(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：手动雇佣（唯一会花彩虹币的动作）。"""
    outcome = Outcome(action=preview.action)
    hire_id = sp.num((preview.action.get("params") or {}).get("hire_id")) or 1
    try:
        result = fpd.hire_once(hire_id, ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1
    _emit(sink, ("✔ " if result.get("status") == "success" else "✗ ")
          + str(result.get("message") or ""))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") == "success":
        outcome.ok = True
        # 雇佣完把状态落盘，页面不用等下一次全景
        segment = fpd.state_of()
        info = dict(segment.get("info") or {})
        info.update({"hired": True, "hire_left_ms": result.get("hire_left_ms") or 0,
                     "hire_end_ms": result.get("hire_end_ms") or 0,
                     "sleeping": False, "sleep_left_ms": 0, "wake_at_ms": 0,
                     "can_find": True})
        fpd.save({"status": "success", "message": result.get("message"), "info": info,
                  "offers": [], "sent": 1, "hired_at": result.get("hire_end_ms")})
    else:
        outcome.errors.append(str(result.get("message") or "雇佣失败"))
    return outcome


# ---- 神秘商店（彩券 / 水晶兑换）：查 / 自动一轮 / 单件兑换 / 名单 / 保底 ----

def _secretshop_segment() -> dict:
    return fss.state_of()


def _secretshop_stock(ctx: Context) -> dict:
    return fss.stock_of(ctx.store)


def _prepare_secretshop_query(action: dict, ctx: Context) -> Preview:
    """「只刷新商店」预演 —— 一条只读 `secretshop`，**一条兑换都不发**。"""
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = _secretshop_segment()
    if segment:
        preview.lines.append(f"上次（{segment.get('checked_at') or '—'}）："
                             + fss.describe(segment))
        offers = segment.get("offers") or []
        for offer in offers[:8]:
            preview.lines.append(
                f"  {offer.get('shop_label')} ｜ {offer.get('name')}×{offer.get('count')}"
                f" ｜ {fss.cost_text(offer.get('cost') or [])}"
                f" ｜ 剩 {'不限' if int(offer.get('buy_left') or 0) < 0 else offer.get('buy_left')}")
    else:
        preview.lines.append("还没查过神秘商店 —— 这次拉一次（只读）")
    preview.notes.append("`secretshop` 只读，body 只有签名参数；`coupon_shop` / `crystal_shop` "
                         "是两个商店数组（抓包没给 msg_type，解析按字段名扫，不猜数字）。")
    preview.notes.append("刷新点：每天 20:00（用户口径）。响应里带 `next_refresh_time` 就听"
                         "服务端的，没带就按本地「下一次 20:00」算。")
    preview.expected = [
        "发一条只读 secretshop，把两个商店的商品与 buy_count_left 落盘",
        "不发任何 secretshop/buy —— 想兑换用「自动兑换一轮」或逐件「兑换」",
    ]
    try:
        preview.requests = [fss.preview_query_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_secretshop_query(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    outcome = Outcome(action=preview.action)
    try:
        result = fss.fetch_shop(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                                use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1
    _emit(sink, ("✔ " if result.get("status") == "success" else "✗ ")
          + str(result.get("message") or ""))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") != "success":
        outcome.errors.append(str(result.get("message") or "拉神秘商店失败"))
        return outcome
    outcome.ok = True
    old = _secretshop_segment()
    fss.save({"offers": result.get("offers") or [],
              "next_refresh_ms": result.get("next_refresh_ms"),
              "buys": list(old.get("buys") or []), "skips": [], "sent": 1})
    return outcome


def _prepare_secretshop_auto(action: dict, ctx: Context) -> Preview:
    """「自动兑换一轮」预演 —— 列出名单 / 保底 + 按**上次那份**商店算「大概会换哪几件」。

    真正要换什么取决于执行那一刻拉回来的商品（20:00 之后可能已经换了一批），
    所以这里只给**上次快照**的试算，并说清楚这一点，不编造。
    """
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    segment = _secretshop_segment()
    watch = fss.load_watch()
    stock = _secretshop_stock(ctx)
    preview.lines.append(
        f"自动兑换 {'开' if watch.get('enabled') else '关'}｜名单 {len(watch.get('items') or [])} 件｜"
        f"扭蛋券 {'开' if watch.get('gacha') else '关'}｜"
        f"保底 彩券 {watch.get('coupon_floor')} / 水晶 {watch.get('crystal_floor')}")
    if watch.get("items"):
        preview.lines.append("名单：" + "、".join(one["name"] for one in watch["items"][:8])
                             + (" …" if len(watch["items"]) > 8 else ""))
    else:
        preview.lines.append("名单是空的 —— 只按扭蛋券规则换（扭蛋券关了就是一条都不换）")
    if not watch.get("enabled"):
        preview.problems.append("自动兑换总开关关着：打开「自动兑换」或手动逐件兑换")
    if segment:
        trial = fss.plan(segment.get("offers") or [], stock, watch)
        preview.lines.append("按上次那份商店试算：" + fss.plan_text(trial))
        for one in trial["skips"][:6]:
            preview.lines.append(f"  跳过 {one['name']}：{one['reason']}")
    else:
        preview.lines.append("还没查过商店 —— 执行时会先拉一次（只读）再判定")
    preview.notes.append("判定顺序：已兑完（buy_count_left=0）→ 扭蛋券（开关 + 彩券/水晶保底）"
                         "→ 在不在名单 → 够不够钱（按本轮已花逐笔扣）→ 单轮上限 "
                         f"{fss.DEFAULT_MAX_BUYS} 次。")
    preview.notes.append("`secretshop/buy` 的 `type` 是**商店号**（1 彩券 / 2 水晶），"
                         "`item_id` 是**要买的东西**；`rainbow_coin` 恒 0。")
    preview.expected = [
        "拉一条只读 secretshop 拿最新商品（20:00 后可能已换一批）",
        "读本地库存（两个仓 + 特殊仓，0 发包）",
        "按名单 + 保底逐条 secretshop/buy；第一条真失败就停，不硬打后面的",
        "结果与到手物品落进 checkin_state.json 的 farm_secretshop 段",
    ]
    try:
        preview.requests = [fss.preview_query_request(ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_secretshop_auto(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行：拉商店 → 读库存 → 判定 → 逐条兑换（第一条真失败即停）→ 落盘。"""
    outcome = Outcome(action=preview.action)
    watch = fss.load_watch()
    if not watch.get("enabled"):
        outcome.errors.append("自动兑换总开关关着")
        return outcome
    try:
        shop = fss.fetch_shop(ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                              use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 1
    _emit(sink, ("✔ " if shop.get("status") == "success" else "✗ ")
          + str(shop.get("message") or ""))
    if shop.get("status") != "success":
        outcome.errors.append(str(shop.get("message") or "拉神秘商店失败"))
        return outcome

    offers = shop.get("offers") or []
    stock = _secretshop_stock(ctx)
    trial = fss.plan(offers, stock, watch)
    if not trial["buys"]:
        outcome.ok = True
        outcome.lines = [fss.plan_text(trial)]
        _emit(sink, "· " + fss.plan_text(trial))
        fss.save({"offers": offers, "next_refresh_ms": shop.get("next_refresh_ms"),
                  "buys": [], "skips": trial["skips"], "sent": 1})
        return outcome

    done: list[dict] = []
    current = offers
    for buy in trial["buys"]:
        result = fss.buy_once(buy["shop"], buy["item_id"], ctx.token, fv=ctx.fv,
                              timeout=ctx.timeout, use_proxy=ctx.use_proxy)
        outcome.sent += int(result.get("sent") or 1)
        ok = result.get("status") == "success"
        _emit(sink, ("✔ " if ok else "✗ ")
              + f"{buy['shop_label']} {buy['name']}×{buy['count']} → "
              + str(result.get("message") or ""))
        done.append(dict(buy, ok=ok, message=result.get("message")))
        if result.get("offers"):
            current = result["offers"]        # 响应带回新商店状态就顺手更新
        if not ok:
            outcome.errors.append(str(result.get("message") or "兑换失败"))
            break                             # 真失败就停
    outcome.ok = any(one.get("ok") for one in done) and not outcome.errors
    outcome.lines = [one.get("message") or "" for one in done]
    fss.save({"offers": current, "next_refresh_ms": shop.get("next_refresh_ms"),
              "buys": done, "skips": trial["skips"], "sent": outcome.sent})
    return outcome


def _prepare_secretshop_buy(action: dict, ctx: Context) -> Preview:
    """「兑换单件」预演 —— 用上次落盘的商店校验，够就给出那一条签名请求。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action),
                      origin="农场 sig 链路（sweet.api）", base_ms=ctx.base_ms)
    item_id = sp.num(params.get("item_id"))
    shop = sp.num(params.get("shop"))
    segment = _secretshop_segment()
    offers = segment.get("offers") or []
    if item_id is None or shop is None:
        preview.problems.append("没有选中要兑换的东西（先点一次「刷新商店」）")
        return preview
    offer = next((one for one in offers
                  if int(one.get("item_id") or 0) == int(item_id)
                  and int(one.get("shop") or 0) == int(shop)), None)
    if offer is None:
        preview.problems.append(f"{fss.item_label(item_id)} 不在上次那份商店列表里 —— "
                                "先「刷新商店」再换")
        return preview
    if int(offer.get("buy_left") or 0) == 0:
        preview.problems.append(f"{offer.get('name')} 已经兑完了（buy_count_left=0）")
        return preview
    stock = _secretshop_stock(ctx)
    ok, why = fss.can_pay(offer.get("cost") or [], stock)
    if not ok:
        preview.problems.append(why)
        return preview
    preview.lines.append(
        f"{offer.get('shop_label')} ｜ {offer.get('name')}×{offer.get('count')}"
        f" ｜ 花 {fss.cost_text(offer.get('cost') or [])}"
        f" ｜ 剩 {'不限' if int(offer.get('buy_left') or 0) < 0 else offer.get('buy_left')}")
    preview.notes.append("`buy` 参数：`type=商店号`（1 彩券 / 2 水晶）+ `item_id=要买的东西`"
                         " + `rainbow_coin=0`；抓包逐字。")
    preview.expected = [f"到手 {offer.get('name')}×{offer.get('count')}",
                        "商店列表按回执更新（同一件可能变成已兑完）"]
    try:
        preview.requests = [fss.preview_buy_request(int(shop), int(item_id),
                                                    ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_secretshop_buy(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    outcome = Outcome(action=preview.action)
    params = dict(preview.action.get("params") or {})
    shop = int(sp.num(params.get("shop")) or 0)
    item_id = int(sp.num(params.get("item_id")) or 0)
    result = fss.buy_once(shop, item_id, ctx.token, fv=ctx.fv,
                          timeout=ctx.timeout, use_proxy=ctx.use_proxy)
    outcome.sent = int(result.get("sent") or 1)
    _emit(sink, ("✔ " if result.get("status") == "success" else "✗ ")
          + str(result.get("message") or ""))
    outcome.lines = [str(result.get("message") or "")]
    if result.get("status") != "success":
        outcome.errors.append(str(result.get("message") or "兑换失败"))
        return outcome
    outcome.ok = True
    old = _secretshop_segment()
    offers = result.get("offers") or old.get("offers") or []
    buys = list(old.get("buys") or [])
    buys.append({"shop": shop, "shop_label": fss.SHOP_LABELS.get(shop, str(shop)),
                 "item_id": item_id, "name": fss.item_label(item_id), "count": 1,
                 "ok": True, "message": result.get("message"), "manual": True})
    fss.save({"offers": offers,
              "next_refresh_ms": old.get("next_refresh_ms"),
              "buys": buys[-20:], "skips": [], "sent": 1})
    return outcome


def _prepare_secretshop_watch(action: dict, ctx: Context) -> Preview:
    """自动兑换名单的「加入 / 移出」—— **纯本地写**。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fss.load_watch()
    item_id = sp.num(params.get("item_id"))
    op = str(params.get("op") or "add").strip().lower()
    if item_id is None:
        preview.problems.append("没有选中物品（先点一次「刷新商店」再选）")
        return preview
    ids = [entry["item_id"] for entry in watch.get("items") or []]
    name = fss.item_label(item_id)
    if op == "remove":
        if item_id not in ids:
            preview.problems.append(f"{name} 本来就不在名单里")
            return preview
        preview.lines.append(f"从名单移出：{name}（{item_id}）")
    else:
        if item_id in ids:
            preview.problems.append(f"{name} 已经在名单里了")
            return preview
        preview.lines.append(f"加入名单：{name}（{item_id}）→ 共 {len(ids) + 1} 件")
    preview.local = True
    preview.targets = {"mode": "watch", "op": op, "item_id": int(item_id)}
    preview.expected = [
        "只写本号 secretshop_watch.json（不发包、不动游戏里的任何东西）",
        "下一轮「自动兑换」才会按新名单判定；扭蛋券不看名单（走它自己的开关 + 保底）",
    ]
    return preview


def _prepare_secretshop_floors(action: dict, ctx: Context) -> Preview:
    """扭蛋券开关 + 彩券/水晶保底 —— **纯本地写**（改完自动保存）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    watch = fss.load_watch()
    gacha_raw = params.get("gacha")
    gacha = watch.get("gacha") if gacha_raw in (None, "") else bool(sp.num(gacha_raw))
    coupon = sp.num(params.get("coupon_floor"))
    crystal = sp.num(params.get("crystal_floor"))
    coupon = int(watch.get("coupon_floor") or 0) if coupon is None else max(0, int(coupon))
    crystal = int(watch.get("crystal_floor") or 0) if crystal is None else max(0, int(crystal))
    preview.local = True
    preview.targets = {"mode": "floors", "gacha": bool(gacha),
                       "coupon_floor": coupon, "crystal_floor": crystal}
    preview.lines.append(f"扭蛋券自动兑换：{'开' if gacha else '关'}")
    preview.lines.append(f"保底：彩券每种至少留 {coupon}｜水晶每种至少留 {crystal}")
    preview.expected = [
        "只写本号 secretshop_watch.json（不发包）",
        "保底只约束扭蛋券：换完之后某颜色低于保底就不换；名单里的普通物品不受影响",
    ]
    return preview


def _run_secretshop_watch(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行本地写：改名单 / 改保底（毫秒级，无网络）。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    watch = fss.load_watch()
    items = [dict(entry) for entry in watch.get("items") or []]
    mode = plan.get("mode")
    if mode == "floors":
        watch["gacha"] = bool(plan.get("gacha"))
        watch["coupon_floor"] = int(plan.get("coupon_floor") or 0)
        watch["crystal_floor"] = int(plan.get("crystal_floor") or 0)
        saved = fss.save_watch(watch)
        outcome.lines.append(
            f"已保存：扭蛋券 {'开' if saved['gacha'] else '关'}｜"
            f"保底 彩券 {saved['coupon_floor']} / 水晶 {saved['crystal_floor']}")
        outcome.ok = True
        return outcome
    item_id = int(plan.get("item_id") or 0)
    if plan.get("op") == "remove":
        items = [one for one in items if int(one["item_id"]) != item_id]
        outcome.lines.append(f"已移出名单：{fss.item_label(item_id)}")
    else:
        if not any(int(one["item_id"]) == item_id for one in items):
            items.append({"item_id": item_id, "name": fss.item_label(item_id)})
        outcome.lines.append(f"已加入名单：{fss.item_label(item_id)}（共 {len(items)} 件）")
    watch["items"] = items
    fss.save_watch(watch)
    outcome.ok = True
    return outcome


# ---- 果园花圃（果树 / 花丛）：四个写动作共用一套「解析点号 → 计划 → 预演」----

#: 一轮最多收几棵 —— **0 = 不限**（2026-10-20 用户要求：收获不要设上限轮次）。
#: 一棵一条 `fruit/harvest`，成熟多少收多少；>0 时才截断。
ORCHARD_MAX_PER_ROUND = 0

#: 一轮最多收几只蜂箱 —— 0 = 不限（一只一条 `beehive/harvest`）。
HIVE_MAX_PER_ROUND = 0

#: 动作 id → 模块里的 op（收获 / 复活 / 请求复活 / 砍伐）
_ORCHARD_OP_OF = {
    "farm.orchard.harvest": fte.OP_HARVEST,
    "farm.orchard.revive": fte.OP_REVIVE,
    "farm.orchard.request": fte.OP_REQUEST,
    "farm.orchard.clean": fte.OP_CLEAN,
}


def _prepare_orchard(action: dict, ctx: Context) -> Preview:
    """果园花圃的单目标动作预演 —— 只读库里那份快照，**不发包**。

    四种动作共用：先按界面上的点号（`tree:9467803654` / `bush:9465…`）找回那一行，
    再让 `farm_terrain.plan()` 判「这一步能不能发、要发什么」。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    op = _ORCHARD_OP_OF.get(str((action or {}).get("id") or ""))
    if op is None:
        preview.problems.append(f"不认识的果园动作：{(action or {}).get('id')}")
        return preview
    snap = _orchard_snapshot(ctx)
    if not snap["trees"] and not snap["bushes"]:
        preview.problems.append("库里没有果树 / 花丛 —— 先点「⟳ 获取最新数据」"
                                "（果树 106xxx 要 Lv15、花丛 108xxx 要 Lv39）")
        return preview
    point = fte.parse_point((action.get("params") or {}).get("point"))
    if point is None:
        preview.problems.append("没有选目标（在「目标」下拉里选一个实例，不是物品）")
        return preview
    kind, row_id = point
    info = _orchard_find(snap, kind, row_id)
    if info is None:
        preview.problems.append(f"当前快照里找不到 {fte.KIND_LABELS.get(kind)} #{row_id}"
                                "（可能已经被收/砍，或被别处改过）—— 先刷新一次")
        return preview
    preview.lines.append("目标：" + fte.describe(info))
    planned = fte.plan(op, kind, info["raw"], stock=snap["stock"], farm_id=snap["farm_id"])
    if not planned.get("ok"):
        preview.problems.append(str(planned.get("why") or "这一步不能发"))
        return preview
    preview.lines.append("将发：" + str(planned.get("label")))
    preview.lines.append("预期：" + str(planned.get("expect") or ""))
    preview.targets = {"mode": "orchard", "op": op, "kind": kind, "id": int(row_id)}
    preview.expected = [
        "只发 **1 条写请求**（不重试、不并行）",
        "服务端 result=1 才把本地那一行改成新状态（server-first；被拒就原样不动）",
    ]
    if op == fte.OP_HARVEST:
        preview.notes.append("`fruit/harvest` 的 `item_id` 是**产物**（苹果 205001），"
                             "不是树的 item_id（106001）—— 客户端 `TreeManager.APIHarvest` 就这么传。")
    elif op == fte.OP_CLEAN:
        tool = (info.get("tool") or {})
        preview.notes.append(f"砍伐会扣 {tool.get('need')} 件 "
                             f"{fte.item_label(tool.get('item_id'))}（优先绑定园艺刀 901007），"
                             "**树/丛永久消失**，要重新种。")
    elif op == fte.OP_REVIVE:
        preview.notes.append("复活消耗**一次性**的复活机会；复活过的枯树/枯丛只能砍。")
    else:
        preview.notes.append("请求复活不消耗自己的机会，只是让好友农场出现「可复活」标记。")
    try:
        preview.requests = [fte.preview_request(
            op, kind, info["raw"], ctx.token, fv=ctx.fv,
            stock=snap["stock"], farm_id=snap["farm_id"])]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _prepare_orchard_all(action: dict, ctx: Context) -> Preview:
    """「收全部可收」预演 —— 一棵一条 `fruit/harvest`，逐条列出来。"""
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    snap = _orchard_snapshot(ctx)
    ripe = [one for one in snap["trees"] if one["ripe"]]
    if not snap["trees"]:
        preview.problems.append("库里没有果树 —— 先点「⟳ 获取最新数据」")
        return preview
    if not ripe:
        preview.problems.append("当前没有已成熟的果树（left_time>0 且没到 "
                                "produce_start_time+配置时长）—— 一条都不发")
        return preview
    # 0 = 不限：成熟多少收多少（2026-10-20）；>0 时才截断
    targets = (list(ripe) if ORCHARD_MAX_PER_ROUND <= 0
               else ripe[:ORCHARD_MAX_PER_ROUND])
    preview.lines.append(f"可收 {len(ripe)} 棵，这一轮收 {len(targets)} 棵"
                         + (f"（其余 {len(ripe) - len(targets)} 棵下一轮）"
                            if len(ripe) > len(targets) else ""))
    for one in targets:
        preview.lines.append("  · " + fte.describe(one))
    preview.targets = {"mode": "orchard_all", "op": fte.OP_HARVEST,
                       "ids": [one["id"] for one in targets]}
    preview.expected = [f"**{len(targets)} 条** `fruit/harvest`（一棵一条），逐条发、"
                        "第一次失败就停", "每条受理后才把那棵树的 collect_count+1"]
    preview.notes.append("`fruit/harvest` 只吃一个 tree_id，所以不能合并成一条；"
                         "间隔 1.2 秒，不背靠背。")
    try:
        preview.requests = [fte.preview_request(fte.OP_HARVEST, fte.KIND_TREE, one["raw"],
                                               ctx.token, fv=ctx.fv, stock=snap["stock"])
                            for one in targets]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _run_orchard(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行单目标动作：`plan → 签名 → 发 1 条 → 判 result → 回写`。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "orchard":
        outcome.errors.append(f"不认识的果园操作：{plan.get('mode')}")
        return outcome
    snap = _orchard_snapshot(ctx)
    info = _orchard_find(snap, plan["kind"], int(plan["id"]))
    if info is None:
        outcome.errors.append(f"当前快照里找不到 {fte.KIND_LABELS.get(plan['kind'])} "
                              f"#{plan['id']} —— 先刷新一次再试")
        return outcome
    try:
        result = fte.run(ctx.store, plan["op"], plan["kind"], info["raw"], ctx.token,
                         fv=ctx.fv, stock=snap["stock"], farm_id=snap["farm_id"],
                         timeout=ctx.timeout, use_proxy=ctx.use_proxy)
    except SystemExit as error:                  # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 0 if result.get("src") == "local" else 1
    ok = result.get("status") == "ok"
    _emit(sink, ("✔ " if ok else ("· " if result.get("status") == "skipped" else "✗ "))
          + str(result.get("label") or "") + " → " + str(result.get("message") or ""))
    if result.get("writeback"):
        _emit(sink, "   回写：" + str(result["writeback"]))
    outcome.lines = [str(result.get("message") or "")]
    if ok:
        outcome.ok = True
    elif result.get("status") == "skipped":
        # 本地判据挡下来的（没熟 / 缺工具 / 不能复活）不是「失败」，但也没发包
        outcome.ok = False
        outcome.errors.append(str(result.get("message") or "本地拦下，未发包"))
    else:
        outcome.errors.append(str(result.get("message") or "果园操作失败"))
    return outcome


def _run_orchard_all(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行「收全部可收」：一棵一条，逐条发、第一次失败就停。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "orchard_all":
        outcome.errors.append(f"不认识的果园操作：{plan.get('mode')}")
        return outcome
    snap = _orchard_snapshot(ctx)
    wanted = {int(one) for one in plan.get("ids") or []}
    rows = [one["raw"] for one in snap["trees"] if one["id"] in wanted]
    if not rows:
        outcome.errors.append("这一轮没有可收的果树（快照可能变了）—— 先刷新一次")
        return outcome
    result = fte.run_many(ctx.store, fte.OP_HARVEST, fte.KIND_TREE, rows, ctx.token,
                          fv=ctx.fv, stock=snap["stock"],
                          limit=ORCHARD_MAX_PER_ROUND, timeout=ctx.timeout,
                          use_proxy=ctx.use_proxy, sink=sink)
    outcome.sent = int(result.get("sent") or 0)
    outcome.lines = [f"收了 {outcome.sent}/{len(rows)} 棵"
                     + (f"（停在：{result.get('stop')}）" if result.get("stop") != "ok" else "")]
    for one in result["rows"]:
        if one.get("status") != "ok":
            outcome.errors.append(f"{fte.KIND_LABELS.get(one.get('kind'), '')} "
                                  f"#{one.get('id')}：{one.get('message')}")
            break
    outcome.ok = outcome.sent > 0 and not outcome.errors
    return outcome


# ---- 蜂箱：收蜂糖。手动按「箱里有蜜」，自动化按「满箱」 ----


def _prepare_hive(action: dict, ctx: Context) -> Preview:
    """收蜂糖预演（选中的那一只）—— 只读库里那份快照，**不发包**。"""
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    snap = _hive_snapshot(ctx)
    if not snap["hives"]:
        preview.problems.append("库里没有蜂箱 —— 先点「⟳ 获取最新数据」（蜂箱 107001 要 Lv39）")
        return preview
    point = fte.parse_point((action.get("params") or {}).get("point"))
    if point is None or point[0] != fte.KIND_HIVE:
        preview.problems.append("没选蜂箱（在「目标」下拉里选一个 `hive:` 开头的实例）")
        return preview
    info = _hive_find(snap, point[1])
    if info is None:
        preview.problems.append(f"当前快照里找不到蜂箱 #{point[1]}（可能已被别处改过）"
                                "—— 先刷新一次")
        return preview
    preview.lines.append("目标：" + fte.describe(info))
    planned = fte.plan(fte.OP_HARVEST, fte.KIND_HIVE, info["raw"])
    if not planned.get("ok"):
        preview.problems.append(str(planned.get("why") or "这一步不能发"))
        return preview
    preview.lines.append("将发：" + str(planned.get("label")))
    preview.lines.append("预期：" + str(planned.get("expect") or ""))
    preview.targets = {"mode": "hive", "id": int(info["id"])}
    preview.expected = [
        "只发 **1 条写请求**（`beehive/harvest`，不重试、不并行）",
        "服务端 result=1 才把库里那一行的箱内存蜜改成 0（server-first）",
    ]
    preview.notes.append("body 是 `{beehive_id, item_id:211001}`（2026-10-29 抓包逐字）："
                         "字段名是 `beehive_id`（**不是** `id`），`item_id` 是**产物**蜂糖，"
                         "不是蜂箱的 107001。")
    try:
        preview.requests = [fte.preview_request(fte.OP_HARVEST, fte.KIND_HIVE, info["raw"],
                                              ctx.token, fv=ctx.fv)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _prepare_hive_all(action: dict, ctx: Context, *, auto: bool = False) -> Preview:
    """「收全部」预演 —— 一只一条 `beehive/harvest`。

    `auto=True` 用**自动化口径**（满箱才收，见 `farm_terrain.hive_auto_ready`）；
    `auto=False` 是手动按钮，箱里有蜜就收。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    snap = _hive_snapshot(ctx)
    if not snap["hives"]:
        preview.problems.append("库里没有蜂箱 —— 先点「⟳ 获取最新数据」（蜂箱 107001 要 Lv39）")
        return preview
    ready = [one for one in snap["hives"]
             if (one["auto_ready"] if auto else one["can_harvest"])]
    if not ready:
        if auto:
            preview.problems.append(
                f"没有满箱的蜂箱（自动口径：箱内 ≥{fte.HIVE_AUTO_MIN_HONEY} 蜜才收；"
                "箱里**没有蜜蜂**的，只要有蜜就收）—— 一条都不发")
        else:
            preview.problems.append(
                f"没有满箱的蜂箱（要攒到 {fte.HIVE_FULL} 才能收）—— 一条都不发")
        return preview
    targets = (list(ready) if HIVE_MAX_PER_ROUND <= 0
               else ready[:HIVE_MAX_PER_ROUND])
    preview.lines.append(f"可收 {len(ready)} 只，这一轮收 {len(targets)} 只"
                         + (f"（其余 {len(ready) - len(targets)} 只下一轮）"
                            if len(ready) > len(targets) else ""))
    for one in targets:
        preview.lines.append("  · " + fte.describe(one))
    preview.targets = {"mode": "hive_all", "ids": [one["id"] for one in targets]}
    preview.expected = [f"**{len(targets)} 条** `beehive/harvest`（一只一条），"
                        "逐条发、第一次失败就停",
                        "每条受理后才把那只蜂箱的箱内存蜜改成 0"]
    preview.notes.append("`beehive/harvest` 只吃一个 `beehive_id`，所以不能合并成一条；"
                         "间隔 1.2 秒，不背靠背。蜂糖攒 16 小时一份，所以自动化等满箱再收。")
    try:
        preview.requests = [fte.preview_request(fte.OP_HARVEST, fte.KIND_HIVE, one["raw"],
                                               ctx.token, fv=ctx.fv)
                            for one in targets]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _prepare_hive_auto(action: dict, ctx: Context) -> Preview:
    """自动化通道走的「收全部」（满箱口径）。"""
    return _prepare_hive_all(action, ctx, auto=True)


def _prepare_fishery_fish(action: dict, ctx: Context) -> Preview:
    """钓一次（选中的那种海鲜）—— 只读库里那份快照，**不发包**。

    本地四道拦（都是「服务端一定会拒」的前置条件，所以本地就不发）：
    周期没到（`left_time>0`）/ 本周期已钓满 2 次 / 渔场槽位被占 / 诱饵不够。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    params = dict(action.get("params") or {})
    seafood = sp.num(params.get("seafood_id"))
    if seafood is None:
        preview.problems.append("没选要钓哪种（`seafood_id`：207001 鱼肉 / 207002 龙虾 / "
                                "207003 小鸭羽毛）")
        return preview
    seafood = int(seafood)
    if seafood not in ffi.SEAFOODS:
        preview.problems.append(f"{seafood} 不是鱼饵垂钓的产物（只有 {ffi.SEAFOODS}）")
        return preview
    snap = _fishery_snapshot(ctx)
    if snap["store"] is None:
        preview.problems.append("没有可用数据库（--no-db）：读不到周期与诱饵库存，拒绝执行")
        return preview
    house = snap["fishery"]
    if house is None:
        preview.problems.append(f"快照里没有「熊猫垂钓大师」（{ffi.BUILDING_FISHERY}，Lv27）")
        return preview
    st = snap["state"]
    if not st.get("known"):
        preview.problems.append("这份快照里没有 `msg_type=104` 垂钓状态 —— "
                                "先点「⟳ 获取最新数据」读到周期再判")
        return preview
    if not ffi.can_fish(st):
        preview.problems.append(f"周期没到：{st['state_text']} —— 一条都不发")
        return preview
    if ffi.fishes_left(st) <= 0:
        preview.problems.append(
            f"本周期已钓 {st['fish_count']} 次（上限 {ffi.FISH_PER_CYCLE}）—— 一条都不发")
        return preview
    busy = [one for one in (house.products or [])
            if not fl.is_ready_product(one, now_ms=ctx.base_ms or ffi._now_ms())]
    if busy:
        preview.problems.append(
            f"渔场槽位还被 {len(busy)} 条产物占着（{house.capacity} 个槽位）—— "
            "先收掉它们（渔场的产物 10 秒才完工，收完才能再钓）")
        return preview
    bait = ffi.bait_of(seafood)
    need = ffi.bait_need(seafood)
    have = int(snap["stock"].get(bait, 0)) if bait else 0
    if bait is None:
        preview.problems.append(f"{ffi.item_label(seafood)} 配置表里没有配方，不知道怎么钓")
        return preview
    if have < need:
        preview.problems.append(
            f"诱饵不够：要 {need} 份 {ffi.item_label(bait)}，现有 {have} —— "
            "先让鱼饵厂产出（自动一轮会顺手排产）")
        return preview
    preview.lines.append(f"垂钓 {ffi.item_label(seafood)}（渔场 #{house.id}）"
                         f"｜ 本周期已钓 {st['fish_count']}/{ffi.FISH_PER_CYCLE}"
                         f"｜ 耗 {need} 份 {ffi.item_name(bait)}（现有 {have}）")
    preview.lines.append(f"预期：10 秒后完工 → 用 `factory/harvest` 收（自动一轮会自己收）")
    preview.targets = {"mode": "fishery_fish", "fishery_id": house.id,
                       "seafood_id": seafood}
    preview.expected = [
        "只发 **1 条写请求**（`fishery/fish`，不重试、不并行）",
        "受理后把响应里的 `left_time` / `fish_count` 记进本地（下一拍据此判周期）",
        "产物 10 秒完工，之后 `factory/harvest` 才收得走",
    ]
    preview.notes.append("body 逐字照抓包：`fishery_id + seafood_id + rainbow_coin=undefined`"
                         "（`rainbow_coin` 是字面量 undefined，不是 0）—— 改一个字节签名就不对。")
    try:
        batch = ffi.build_batch(house.id, seafood, ctx.token, ctx.fv)
        fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        preview.requests = [_request_entry(f"垂钓 {ffi.item_label(seafood)}", batch, ctx.token)]
    except SystemExit as error:
        preview.problems.append(str(error).strip())
    return preview


def _prepare_fishery_harvest(action: dict, ctx: Context) -> Preview:
    """**手动收获**（2026-10-31 用户要求）：渔场已完工海鲜 + 鱼饵厂已完工诱饵，各一条。

    为什么单独一个动作：`farm.fishery.auto` 是「一整轮」（收 → 钓 → 等 → 收 → 排产），
    只想把手里那几件收走、不想再钓时没有入口；工厂页的「收完工」又只管
    `farm_factory` 表里那 24 座普通厂（渔场/鱼饵厂不在那张清单里）。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：读不到渔场 / 鱼饵厂的完工情况，拒绝执行")
        return preview
    snap = _fishery_snapshot(ctx)
    houses = [("fishery", "渔场（熊猫垂钓大师 105026）", snap["fishery"]),
              ("bait", "鱼饵厂（鱼饵工厂 105027）", snap["bait_factory"])]
    picked: list[tuple[str, str, object]] = []
    ready_total = 0
    for kind, label, house in houses:
        if house is None:
            continue
        step = ffi.harvest_step(house)
        if step is None:
            continue
        ready_total += len(step["product_ids"])
        picked.append((kind, label, house))
        preview.lines.append(f"{label} #{getattr(house, 'id', '?')}：{step['label']}"
                             f"（product_ids {len(step['product_ids'])} 个合并成一条）")
    if not picked:
        missing = [label for _kind, label, house in houses if house is None]
        preview.problems.append(
            "两处都没有已完工的产物 —— 一条都不发"
            + (f"（这份快照里还没有：{'、'.join(missing)}，先点「⟳ 获取最新数据」）"
               if missing else
               "（在产的点不动：海鲜垂钓后 10 秒完工、诱饵按配方时长，到点再来）"))
        return preview
    preview.targets = {"mode": "fishery_harvest",
                       "houses": [{"kind": kind, "id": getattr(house, "id", None)}
                                  for kind, _label, house in picked]}
    preview.expected = [
        f"共 **{len(picked)} 条** `factory/harvest`，product_ids 合计 {ready_total} 个"
        "（每座厂一条，同一锅的合并发）",
        "受理后按响应把产物从队列里划掉（与手点工厂页「收完工」同一条回写路径）",
        "渔场只有 1 个槽位：收走之后下一拍才排得进新的垂钓",
    ]
    preview.notes.append("`rainbow_coin=0`；`rainbow_discount_item=undefined` 是字面量 —— "
                         "body 逐字照抓包（2026-10-31 `factory/harvest`），改一个字节签名就不对。")
    entries = []
    for _kind, label, house in picked:
        try:
            batch = fl.plan_harvest(house, token=ctx.token, fv=ctx.fv)
            fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        except SystemExit as error:
            preview.problems.append(str(error).strip())
            return preview
        entries.append(_request_entry(label, batch, ctx.token))
    preview.requests = entries
    return preview


def _prepare_fishery_auto(action: dict, ctx: Context) -> Preview:
    """自动一轮的预演：收完工 → 钓（≤2 次）→ 每次等 10 秒再收 → 诱饵不够才排产。

    预演里能签名的步骤都算成请求；「钓完那条的 product_id 只有响应里才有」这种动态步骤
    只写说明（执行时读库再拼），不在这里瞎猜。
    """
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    if ctx.store is None:
        preview.problems.append("没有可用数据库（--no-db）：读不到周期与库存，拒绝执行")
        return preview
    try:
        plan = ffi.preview_round(ctx.store, ctx.token, fv=ctx.fv)
    except SystemExit as error:
        preview.problems.append(str(error).strip())
        return preview
    preview.notes += list(plan["notes"])
    preview.problems += list(plan["problems"])
    if preview.problems:
        return preview
    if not plan["steps"]:
        preview.problems.append("这一轮没有要做的事（周期没到 / 库存不缺）")
        return preview
    preview.lines.append(f"{len(plan['steps'])} 步 → 现在可签名 {len(plan['requests'])} 条"
                         + (f"，另有 {len(plan['dynamic'])} 步要等响应"
                            if plan["dynamic"] else ""))
    for step in plan["steps"]:
        preview.lines.append("  " + str(step.get("label")))
    preview.targets = {"mode": "fishery_auto", "plan": plan}
    preview.requests = list(plan["requests"])
    preview.expected = [
        f"收 {plan['harvested']} 件已完工产物（腾出渔场槽位）",
        f"垂钓 {len(plan['fished'])} 次（周期上限 {ffi.FISH_PER_CYCLE} 次）",
        "每次钓完等 10 秒（配置表产物时长 + 2 秒余量）再收",
        f"鱼饵厂排产 {len(plan['baits'])} 锅（受槽位与原料限制）",
        "周期状态按响应回写（`op_time + left_time` = 下一周期，本地可算）",
    ]
    for line in plan["dynamic"]:
        preview.notes.append(line)
    return preview


def _run_fishery_fish(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行一次垂钓：`签名 → 发 1 条 → 判 result → 记周期`。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "fishery_fish":
        outcome.errors.append(f"不认识的垂钓操作：{plan.get('mode')}")
        return outcome
    try:
        result = ffi.send_fish(ctx.store, plan["fishery_id"], plan["seafood_id"], ctx.token,
                               fv=ctx.fv, timeout=ctx.timeout, use_proxy=ctx.use_proxy)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    ok = result.get("status") == "ok"
    outcome.sent = 0 if result.get("src") == "local" else 1
    _emit(sink, ("✔ " if ok else ("· " if result.get("status") == "skipped" else "✗ "))
          + f"垂钓 {ffi.item_label(plan['seafood_id'])} → {result.get('message')}")
    if result.get("writeback"):
        _emit(sink, "   " + str(result["writeback"]))
    outcome.lines = [str(result.get("message") or "")]
    if ok:
        outcome.ok = True
        if result.get("need_refresh"):
            outcome.need_refresh = True
    elif result.get("status") == "skipped":
        outcome.errors.append(str(result.get("message") or "本地拦下，未发包"))
    else:
        outcome.errors.append(str(result.get("message") or "垂钓失败"))
    return outcome


def _run_fishery_harvest(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行手动收获：**逐座厂一条** `factory/harvest`，现读库再拼（预演到点按钮之间可能变了）。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "fishery_harvest":
        outcome.errors.append(f"不认识的收获操作：{plan.get('mode')}")
        return outcome
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    harvested = 0
    for house in plan.get("houses") or []:
        kind = str(house.get("kind") or "")
        label = "渔场" if kind == "fishery" else "鱼饵厂"
        # 现读：从算预演到真点「发送」之间，可能又完工了几件、也可能已被别人收走
        live = ffi.fishery(ctx.store) if kind == "fishery" else ffi.bait_factory(ctx.store)
        if live is None:
            outcome.errors.append(f"{label}：库里找不到这座厂（快照过期？先刷新一次）")
            break
        step = ffi.harvest_step(live)
        if step is None:
            _emit(sink, f"· {label} 现在没有可收的产物（可能已收走）—— 跳过")
            continue
        try:
            result = ffi.send_harvest(ctx.store, live, ctx.token, fv=ctx.fv,
                                      timeout=ctx.timeout, use_proxy=ctx.use_proxy)
        except SystemExit as error:
            outcome.errors.append(str(error).strip())
            break
        ok = result.get("status") == "ok"
        if result.get("src") != "local":
            outcome.sent += 1
        _emit(sink, ("✔ " if ok else ("· " if result.get("status") == "skipped" else "✗ "))
              + f"{step['label']}（{label}）→ {result.get('message')}")
        if result.get("writeback"):
            _emit(sink, "   " + str(result["writeback"]))
        outcome.reports.append(result)
        outcome.lines.append(f"{label}：{result.get('message') or result.get('status')}")
        if ok:
            harvested += len(result.get("product_ids") or [])
            continue
        if result.get("status") == "skipped":
            continue                      # 本地拦下（没得收）：换下一座，不算失败
        outcome.errors.append(str(result.get("message") or f"{label} 收获失败"))
        break                             # 真失败（网络 / 服务端拒）就停，不硬打第二座
    outcome.ok = not outcome.errors and outcome.sent > 0
    if outcome.ok:
        outcome.lines.insert(0, f"收了 {harvested} 件（{outcome.sent} 条请求）")
    return outcome


def _run_fishery_auto(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行自动一轮：整轮交给 `farm_fishery.run_round`（它负责顺序、等待与回写）。"""
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    try:
        result = ffi.run_round(ctx.store, ctx.token, fv=ctx.fv, timeout=ctx.timeout,
                               use_proxy=ctx.use_proxy, sink=sink)
    except SystemExit as error:
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = int(result.get("sent") or 0)
    outcome.errors += list(result.get("errors") or [])
    outcome.need_refresh = bool(result.get("need_refresh"))
    outcome.lines = [f"发送 {outcome.sent} 条 ｜ 钓 {result.get('fished', 0)} 次 ｜ "
                     f"收 {result.get('harvested', 0)} 件 ｜ 排产 {result.get('baits', 0)} 锅"]
    for row in result.get("steps") or []:
        outcome.reports.append(row)
    outcome.ok = not outcome.errors and outcome.sent > 0
    if outcome.ok:
        _emit(sink, "✔ " + outcome.lines[0])
    return outcome


def _run_hive(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行收蜂糖：`plan → 签名 → 发 1 条 → 判 result → 回写`。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "hive":
        outcome.errors.append(f"不认识的蜂箱操作：{plan.get('mode')}")
        return outcome
    snap = _hive_snapshot(ctx)
    info = _hive_find(snap, int(plan["id"]))
    if info is None:
        outcome.errors.append(f"当前快照里找不到蜂箱 #{plan['id']} —— 先刷新一次再试")
        return outcome
    try:
        result = fte.run(ctx.store, fte.OP_HARVEST, fte.KIND_HIVE, info["raw"], ctx.token,
                         fv=ctx.fv, timeout=ctx.timeout, use_proxy=ctx.use_proxy)
    except SystemExit as error:                  # 取不到 token
        outcome.errors.append(str(error).strip())
        return outcome
    outcome.sent = 0 if result.get("src") == "local" else 1
    ok = result.get("status") == "ok"
    _emit(sink, ("✔ " if ok else ("· " if result.get("status") == "skipped" else "✗ "))
          + str(result.get("label") or "") + " → " + str(result.get("message") or ""))
    if result.get("writeback"):
        _emit(sink, "   回写：" + str(result["writeback"]))
    outcome.lines = [str(result.get("message") or "")]
    if ok:
        outcome.ok = True
    elif result.get("status") == "skipped":
        outcome.ok = False
        outcome.errors.append(str(result.get("message") or "本地拦下，未发包"))
    else:
        outcome.errors.append(str(result.get("message") or "收蜂糖失败"))
    return outcome


def _run_hive_all(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """执行「收全部」：一只一条，逐条发、第一次失败就停。"""
    outcome = Outcome(action=preview.action)
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "hive_all":
        outcome.errors.append(f"不认识的蜂箱操作：{plan.get('mode')}")
        return outcome
    snap = _hive_snapshot(ctx)
    wanted = {int(one) for one in plan.get("ids") or []}
    rows = [one["raw"] for one in snap["hives"] if one["id"] in wanted]
    if not rows:
        outcome.errors.append("这一轮没有可收的蜂箱（快照可能变了）—— 先刷新一次")
        return outcome
    result = fte.run_many(ctx.store, fte.OP_HARVEST, fte.KIND_HIVE, rows, ctx.token,
                          fv=ctx.fv, limit=HIVE_MAX_PER_ROUND, timeout=ctx.timeout,
                          use_proxy=ctx.use_proxy, sink=sink)
    outcome.sent = int(result.get("sent") or 0)
    outcome.lines = [f"收了 {outcome.sent}/{len(rows)} 只"
                     + (f"（停在：{result.get('stop')}）" if result.get("stop") != "ok" else "")]
    for one in result["rows"]:
        if one.get("status") != "ok":
            outcome.errors.append(f"蜂箱 #{one.get('id')}：{one.get('message')}")
            break
    outcome.ok = outcome.sent > 0 and not outcome.errors
    return outcome


def _prepare_factory_harvest(action: dict, ctx: Context) -> Preview:
    """工厂收获预演：选厂（有完工产品的）→ 前置校验 → 逐厂算请求（新 ts / 新签名）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    factory_id = params.get("factory_id")
    factories = factory_rows(ctx)
    targets, notes = fl.select_ready(factories, factory_id=factory_id)
    preview.notes = list(notes)
    if not targets:
        preview.problems.append(
            f"工厂 {factory_id} 没有完工产品（都还没到点）" if factory_id
            else "所有工厂都没有完工产品（都还没到点）")
        return preview
    preview.problems += fl.precheck_harvest(targets, factories)
    if ctx.base_ms and (time.time() * 1000 - ctx.base_ms) > 10 * 60 * 1000:
        preview.notes.append(f"⚠ 快照已是 {(time.time() * 1000 - ctx.base_ms) / 60000:.0f} 分钟前的，"
                             "产品可能已被收走 —— 更稳的做法是先在顶部点「⟳ 获取最新数据」")

    total = sum(len(t.ready) for t in targets)
    preview.targets = targets
    # 工厂产物进**货仓**（响应里 `warehouses[].category=2`，一个产品 1 份）。
    # 货仓放不下就别发：服务端会回 20007「仓库已满」把整批拒掉，
    # 自动收获还会连着打好几发 —— 和收庄稼同一个道理，先在本地拦住。
    room = fa.warehouse_capacity(ctx.store, fa.PRODUCT_CATEGORY)
    used = fa.warehouse_used(ctx.store, fa.PRODUCT_CATEGORY)
    if room is not None and used is not None and used + total > room:
        preview.problems.append(
            f"货仓放不下：现有 {used}/{room}，这批 {total} 件最多只能再放 {room - used} 件 —— "
            "先出售/消耗或升级仓库（腾出空间后会自动继续收）")
        return preview
    preview.lines.append(f"共 {total} 锅完工产品 → {len(targets)} 条请求（按工厂分组）")
    for target in targets:
        preview.lines.append(f"  · {target.describe()}")
    preview.lines.append(f"数据来源：{ctx.origin}")

    for target in targets:
        try:
            batch = fl.plan_harvest(target, token=ctx.token, fv=ctx.fv)
            fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        except SystemExit as exc:
            preview.problems.append(str(exc).strip())
            return preview
        preview.requests.append(_request_entry(f"{target.name} #{target.id} "
                                               f"{len(target.ready)} 锅", batch, ctx.token))
    preview.expected = [
        f"{total} 个产品出队（farm_factory_product 删行，归档 products[] 同步摘除）",
        f"仓库入库（category=2 工厂产物仓，按响应 items_inc 为准）",
        f"经验（响应 exp_inc，累加进基础段 total_exp/level_exp）",
        f"每个产品一条 factory_log 流水 + 若干 mutation（改动可回溯）",
    ]
    return preview


def _prepare_factory_produce(action: dict, ctx: Context) -> Preview:
    """工厂排产预演：定厂定产品 → 前置校验（产品/槽位/原料/等级）→ 算请求。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    item_id = _crop_id(params)
    factory_id = params.get("factory_id")
    if item_id is None:
        preview.problems.append("没有选产品（工厂行上的「产品」下拉为空）")
        return preview
    factory = next((f for f in factory_rows(ctx)
                    if f.id == int(pl.num(factory_id) or 0)), None)
    if factory is None:
        preview.problems.append(f"当前快照里没有工厂 {factory_id}（先刷新或核对 ID）")
        return preview
    cfg = fl.product_config(item_id)
    preview.targets = (factory, item_id)
    preview.problems += fl.precheck_produce(factory, item_id, store=ctx.store, level=ctx.level)
    if ctx.base_ms and (time.time() * 1000 - ctx.base_ms) > 10 * 60 * 1000:
        preview.notes.append(f"⚠ 快照已是 {(time.time() * 1000 - ctx.base_ms) / 60000:.0f} 分钟前的，"
                             "队列可能已满 —— 更稳的做法是先在顶部点「⟳ 获取最新数据」")
    mats = "、".join(f"{fl.product_label(m['id'])}×{m['count']}" for m in cfg["material"])
    preview.lines.append(f"{factory.describe()}")
    preview.lines.append(f"排产 {cfg['name'] or item_id}（原料 {mats or '—'}，"
                         f"{fl.human_ms((cfg['time_produce'] or 0) * 1000)}）")
    preview.lines.append(f"数据来源：{ctx.origin}")

    try:
        batch = fl.plan_produce(factory, item_id, token=ctx.token, fv=ctx.fv)
        fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview
    preview.requests.append(_request_entry(f"{factory.name} #{factory.id} ← "
                                           f"{cfg['name'] or item_id}", batch, ctx.token))
    preview.expected = [
        f"工厂 {factory.name} #{factory.id} 队列 +1（product 入队，"
        "left_time/produce_start_time 按响应回写）",
        f"扣原料：{mats or '—'}（按响应 items_cost 为准）",
        f"doubleCollect/onBoard 等非列字段原样回写 extra（与真实报文同构）",
        f"一条 factory_log 流水 + 若干 mutation（改动可回溯）",
    ]
    return preview


def _prepare_factory_cancel(action: dict, ctx: Context) -> Preview:
    """取消生产预演：定厂定锅 → 前置校验 → 算请求（#21060 同构：factory_id+product_id+item_id）。"""
    params = dict(action.get("params") or {})
    preview = Preview(action=action, title=action_title(action), origin=ctx.origin,
                      base_ms=ctx.base_ms)
    factory_id = params.get("factory_id")
    product_id = params.get("product_id")
    factory = next((f for f in factory_rows(ctx)
                    if f.id == int(pl.num(factory_id) or 0)), None)
    if factory is None:
        preview.problems.append(f"当前快照里没有工厂 {factory_id}（先刷新或核对 ID）")
        return preview
    if pl.num(product_id) is None:
        preview.problems.append("没有指定要取消哪锅（product_id 缺失）")
        return preview
    product = next((p for p in factory.products
                    if int(pl.num(p.get("product_id")) or 0) == int(pl.num(product_id))), None)
    if product is None:
        preview.problems.append(f"product {product_id} 不在工厂 {factory.id} 的队列里"
                                "（可能已被收掉/取消过，先刷新）")
        return preview
    preview.targets = (factory, int(pl.num(product_id)))
    preview.problems += fl.precheck_cancel(factory, product_id)
    if ctx.base_ms and (time.time() * 1000 - ctx.base_ms) > 10 * 60 * 1000:
        preview.notes.append(f"⚠ 快照已是 {(time.time() * 1000 - ctx.base_ms) / 60000:.0f} 分钟前的，"
                             "这锅可能已经完工 —— 完工的锅该去收获而不是取消")
    cfg = fl.product_config(product.get("item_id"))
    refund = "、".join(f"{fl.product_label(m['id'])}×{m['count']}"
                       for m in cfg["material"]) or "—"
    preview.lines.append(f"{factory.describe()}")
    preview.lines.append(f"取消 {cfg['name'] or product.get('item_id')}"
                         f"（product {product_id}，剩 {fl.human_ms(fl.product_left_ms(product))}）"
                         f" —— 退原料 {refund}，进度作废、不给产物不给经验")
    preview.lines.append(f"数据来源：{ctx.origin}")
    try:
        batch = fl.plan_cancel(factory, product_id, token=ctx.token, fv=ctx.fv)
        fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
    except SystemExit as exc:
        preview.problems.append(str(exc).strip())
        return preview
    preview.requests.append(_request_entry(
        f"{factory.name} #{factory.id} ✕ {cfg['name'] or product_id}", batch, ctx.token))
    preview.expected = [
        f"工厂 {factory.name} #{factory.id} 队列 -1（product {product_id} 出队删行，"
        "归档 products[] 同步摘除）",
        f"退原料：{refund}（按响应 items_inc 为准，category=1）",
        "不发产物、不发经验 —— 470 响应不回显 product_id，回写锚点 = 请求里的 product_id",
        "一条 factory_log(kind=cancel) 流水 + 若干 mutation（改动可回溯）",
    ]
    return preview


_PREPARERS = {
    "harvest.ripe": _prepare_harvest,
    "harvest.item": _prepare_harvest,
    "harvest.field": _prepare_harvest,
    "plant.all": _prepare_plant,
    "plant.field": _prepare_plant,
    "animal.feed": _prepare_animal_feed,
    "animal.feed.yard": _prepare_animal_feed,
    "animal.harvest": _prepare_animal_harvest,
    "animal.harvest.yard": _prepare_animal_harvest,
    "animal.auto": _prepare_animal_auto,
    "factory.harvest": _prepare_factory_harvest,
    "factory.harvest.one": _prepare_factory_harvest,
    "factory.produce": _prepare_factory_produce,
    "factory.cancel": _prepare_factory_cancel,
    "order.run": _prepare_order,
    "order.submit": _prepare_order,
    "order.reward": _prepare_order,
    "order.refuse": _prepare_order,
    "order.refresh": _prepare_order,
    "order.box": _prepare_order,
    "order.auto": _prepare_order,
    "order.cleanup": _prepare_order,
    "order.rule.save": _prepare_rule,
    "order.blacklist.add": _prepare_rule,
    "order.blacklist.remove": _prepare_rule,
    "warehouse.policy.save": _prepare_warehouse,
    "warehouse.policy.drop": _prepare_warehouse,
    "warehouse.seed": _prepare_warehouse,
    "warehouse.restock": _prepare_warehouse,
    "warehouse.sell": _prepare_warehouse,
    "recover.apply": _prepare_recover,
    "checkin.daily": _prepare_checkin,
    "checkin.refresh": _prepare_checkin,
    "checkin.tree": _prepare_checkin,
    "farm.signin": _prepare_farm_signin,
    "farm.giftbox": _prepare_farm_giftbox,
    "farm.ad": _prepare_farm_ad,
    "farm.nest": _prepare_farm_nest,
    "farm.market": _prepare_farm_market,
    "farm.market.keep": _prepare_farm_market_keep,
    "farm.market.watch": _prepare_farm_market_watch,
    "farm.npc": _prepare_farm_npc,
    "farm.npc.watch": _prepare_farm_npc_watch,
    "farm.train": _prepare_farm_train,
    "farm.train.watch": _prepare_farm_train_watch,
    "farm.train.load": _prepare_train_load,
    "farm.train.collect": _prepare_train_collect,
    "farm.panda": _prepare_farm_panda,
    "farm.panda.watch": _prepare_farm_panda_watch,
    "farm.panda.hire": _prepare_panda_hire,
    "farm.secretshop": _prepare_secretshop_auto,
    "farm.secretshop.query": _prepare_secretshop_query,
    "farm.secretshop.buy": _prepare_secretshop_buy,
    "farm.secretshop.watch": _prepare_secretshop_watch,
    "farm.secretshop.floors": _prepare_secretshop_floors,
    "farm.orchard.harvest": _prepare_orchard,
    "farm.orchard.revive": _prepare_orchard,
    "farm.orchard.request": _prepare_orchard,
    "farm.orchard.clean": _prepare_orchard,
    "farm.orchard.harvest_all": _prepare_orchard_all,
    "farm.hive.harvest": _prepare_hive,
    "farm.hive.harvest_all": _prepare_hive_all,
    "farm.hive.auto": _prepare_hive_auto,
    "farm.fishery.fish": _prepare_fishery_fish,
    "farm.fishery.harvest": _prepare_fishery_harvest,
    "farm.fishery.auto": _prepare_fishery_auto,
}


def build_preview(ctx: Context, action: dict) -> Preview:
    """**预演入口**（唯一）：规范化动作 → Preview。整条路径不引用任何发包函数。"""
    action_id = str((action or {}).get("id") or "")
    spec = action_spec(action_id)                 # 不认识的动作在这里就报出来
    normalized = {"id": action_id, "params": dict(action.get("params") or {})}
    prepare = _PREPARERS[action_id]
    preview = prepare(normalized, ctx)
    if not preview.title:
        preview.title = action_title(normalized)
    preview.action = normalized
    preview.lines = preview.lines or [spec.get("desc", "")]
    return preview


# ============================================================================
# 六、执行：verify → send → 解析 → 判 result → 回写库（逐条、失败即停、不重试）
# ============================================================================

@dataclass
class Outcome:
    """一次执行的结果（成功失败都返回，界面与 CLI 只看它）。"""

    action: dict = field(default_factory=dict)
    ok: bool = False
    aborted: bool = False
    sent: int = 0
    lines: list[str] = field(default_factory=list)
    reports: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: 被「新鲜度闸」挡下（数据过期）→ 调用方应先取一次最新数据，而不是重试发包。
    need_refresh: bool = False

    def summary(self) -> str:
        if self.aborted:
            return "已中止：" + ("；".join(self.errors) or "前置校验未通过")
        head = f"{'✔ 完成' if self.ok else '✗ 未完成'}：发出 {self.sent} 条请求"
        if self.reports:
            applied = sum(1 for r in self.reports if getattr(r, "applied", False))
            head += f" ｜ 入账 {applied}/{len(self.reports)} 条"
        if self.errors:
            head += " ｜ " + "；".join(self.errors[:2])
        return head


def _emit(sink, text: str) -> None:
    """进度回调（界面用它边跑边显示；CLI 直接用 print）。"""
    if sink is None:
        print(text)
        return
    try:
        sink(text)
    except Exception:  # noqa: BLE001 —— 回显失败不能影响发包/回写
        pass


def _run_harvest(preview: Preview, ctx: Context, *, sink=None, sender=None,
                 delay: float | None = None, timeout: float | None = None) -> Outcome:
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = hv.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE or hv.send_batch
    targets = list(preview.targets or [])
    for index, target in enumerate(targets, 1):
        # 每条**当场重取新 ts、重算签名**：绝不复用预演时的 ts（复用就是「账号异常」的成因）
        batch = hv.plan_batch(target, token=ctx.token, fv=ctx.fv)
        hv.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        label = f"{pl.field_label(target.item_id)} {len(target.rows)} 块"
        _emit(sink, f"[{index}/{len(targets)}] {label} ts={batch.ts} 发送中…")
        try:
            _req, response_text, status, payload, req_path, resp_path = send(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            outcome.errors.append(f"第 {index} 条请求失败（已停止，不重试）："
                                  f"{type(error).__name__}: {error}")
            return outcome
        outcome.sent += 1
        outcome.paths += [req_path, resp_path]
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            outcome.errors.append(f"第 {index} 条响应不是 JSON（HTTP {status}）："
                                  f"{str(payload)[:120]} —— 已停止，未回写数据库")
            return outcome
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            outcome.errors.append(f"第 {index} 条未被受理（HTTP {status} result={code}{('，' + hv.result_note(code)) if hv.result_note(code) else ''}）—— "
                                  f"已停止，不重试、未回写数据库；报文 {resp_path.name}")
            return outcome
        report = hv.apply_harvest_response(ctx.store, response_doc, sent_ids=target.ids,
                                           source=f"{HARVEST_SOURCE}:{batch.ts}",
                                           note=f"{label}（看板操作台）")
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"第 {index} 条已被服务端受理，但数据库回写有报错："
                                  f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
        if index < len(targets) and delay:
            time.sleep(delay)
    outcome.ok = not outcome.errors and len(outcome.reports) == len(targets)
    return outcome


def _run_plant(preview: Preview, ctx: Context, *, sink=None, sender=None,
               delay: float | None = None, timeout: float | None = None) -> Outcome:
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    targets = preview.targets or []
    plans = [targets] if isinstance(targets, pl.Plan) else list(targets)   # 兼容旧的单 Plan 形态
    if not plans:
        outcome.errors.append("预演里没有种植计划")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = pl.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE or pl.send_batch
    for index, plan in enumerate(plans, 1):
        # 每条**当场重取新 ts、重算签名**：绝不复用预演时的 ts（复用就是「账号异常」的成因）
        batch = pl.plan_batch(plan, token=ctx.token, fv=ctx.fv)
        pl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        label = f"{pl.field_label(plan.item_id)} {plan.count} 块"
        _emit(sink, f"[{index}/{len(plans)}] {label} ts={batch.ts} 发送中…")
        try:
            _req, response_text, status, payload, req_path, resp_path = send(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            outcome.errors.append(f"第 {index} 条请求失败（已停止，不重试）："
                                  f"{type(error).__name__}: {error}")
            return outcome
        outcome.sent += 1
        outcome.paths += [req_path, resp_path]
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            outcome.errors.append(f"第 {index} 条响应不是 JSON（HTTP {status}）："
                                  f"{str(payload)[:120]} —— 已停止，未回写数据库")
            return outcome
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            outcome.errors.append(f"第 {index} 条未被受理（HTTP {status} result={code}）—— "
                                  f"已停止，不重试、未回写数据库；报文 {resp_path.name}")
            return outcome
        report = pl.apply_plant_response(ctx.store, response_doc, sent_ids=tuple(plan.ids),
                                         item_id=plan.item_id,
                                         source=f"{PLANT_SOURCE}:{batch.ts}",
                                         note=f"{label}（看板操作台）")
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"第 {index} 条已被服务端受理，但数据库回写有报错："
                                  f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
        if index < len(plans) and delay:
            time.sleep(delay)
    outcome.ok = not outcome.errors and len(outcome.reports) == len(plans)
    return outcome


def _run_animal_feed(preview: Preview, ctx: Context, *, sink=None, sender=None,
                     delay: float | None = None, timeout: float | None = None) -> Outcome:
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    plans = list(preview.targets or [])
    if not plans:
        outcome.errors.append("预演里没有喂养计划")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = fa.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE or fa.send_batch
    for index, plan in enumerate(plans, 1):
        # 每条**当场重取新 ts、重算签名**：绝不复用预演时的 ts（复用就是「账号异常」的成因）
        batch = fa.plan_batch(plan, token=ctx.token, fv=ctx.fv)
        fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        label = f"{plan.cfg.get('name') or plan.species_id} {plan.count} 只 → {plan.product_id}"
        _emit(sink, f"[{index}/{len(plans)}] {label} ts={batch.ts} 发送中…")
        try:
            _req, response_text, status, payload, req_path, resp_path = send(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            outcome.errors.append(f"第 {index} 条请求失败（已停止，不重试）："
                                  f"{type(error).__name__}: {error}")
            return outcome
        outcome.sent += 1
        outcome.paths += [req_path, resp_path]
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            outcome.errors.append(f"第 {index} 条响应不是 JSON（HTTP {status}）："
                                  f"{str(payload)[:120]} —— 已停止，未回写数据库")
            return outcome
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            outcome.errors.append(f"第 {index} 条未被受理（HTTP {status} result={code}）—— "
                                  f"已停止，不重试、未回写数据库；报文 {resp_path.name}")
            return outcome
        # plan 一起传进去：响应只回 animal_id/last_feed_time，产物与饲料链要靠它补齐
        report = fa.apply_feed_response(ctx.store, response_doc, plan=plan,
                                        sent_animals=tuple(plan.ids),
                                        source=f"{FEED_SOURCE}:{batch.ts}",
                                        note=f"{label}（看板操作台）")
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"第 {index} 条已被服务端受理，但数据库回写有报错："
                                  f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
        if index < len(plans) and delay:
            time.sleep(delay)
    outcome.ok = not outcome.errors and len(outcome.reports) == len(plans)
    return outcome


def _run_animal_harvest(preview: Preview, ctx: Context, *, sink=None, sender=None,
                        delay: float | None = None, timeout: float | None = None) -> Outcome:
    """执行收货：逐条发送（每条当场重取 ts / 重算签名），受理后按响应回写。

    与喂养逐条对称；区别只在回写函数（`apply_harvest_response`）与幂等键前缀。
    """
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    plans = list(preview.targets or [])
    if not plans:
        outcome.errors.append("预演里没有收货计划")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = fa.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE or fa.send_batch
    for index, plan in enumerate(plans, 1):
        batch = fa.plan_harvest_batch(plan, token=ctx.token, fv=ctx.fv)
        fa.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        label = f"{plan.cfg.get('name') or plan.species_id} {plan.count} 只 → 收产物 {plan.product_id}"
        _emit(sink, f"[{index}/{len(plans)}] {label} ts={batch.ts} 发送中…")
        try:
            _req, response_text, status, payload, req_path, resp_path = send(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            outcome.errors.append(f"第 {index} 条请求失败（已停止，不重试）："
                                  f"{type(error).__name__}: {error}")
            return outcome
        outcome.sent += 1
        outcome.paths += [req_path, resp_path]
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            outcome.errors.append(f"第 {index} 条响应不是 JSON（HTTP {status}）："
                                  f"{str(payload)[:120]} —— 已停止，未回写数据库")
            return outcome
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            outcome.errors.append(f"第 {index} 条未被受理（HTTP {status} result={code}）—— "
                                  f"已停止，不重试、未回写数据库；报文 {resp_path.name}")
            return outcome
        report = fa.apply_harvest_response(ctx.store, response_doc, plan=plan,
                                           sent_animals=tuple(plan.ids),
                                           source=f"{ANIMAL_HARVEST_SOURCE}:{batch.ts}",
                                           note=f"{label}（看板养殖页）")
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"第 {index} 条已被服务端受理，但数据库回写有报错："
                                  f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
        if index < len(plans) and delay:
            time.sleep(delay)
    outcome.ok = not outcome.errors and len(outcome.reports) == len(plans)
    return outcome


def _run_animal_auto(preview: Preview, ctx: Context, *, sink=None, sender=None,
                     delay: float | None = None, timeout: float | None = None) -> Outcome:
    """执行「自动喂养一轮」：收饲料厂成品 → 喂空闲动物 → 缺的排产（三种端点各走各的执行器）。

    分段委托给已验证的三个执行器（`_run_factory_harvest` / `_run_animal_feed` /
    `_run_factory_produce`），这样每条请求的 ts/签名、回写、幂等键都和手点按钮**完全一致**；
    任一段失败就停下（后面的段依赖前面的结果：没收到饲料就喂不上）。
    """
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    animal_harvest = list(plan.get("animal_harvest") or [])
    harvest = list(plan.get("harvest") or [])
    feeds = list(plan.get("feeds") or [])
    produces = list(plan.get("produces") or [])
    if not (animal_harvest or harvest or feeds or produces):
        outcome.errors.append("预演里没有可执行的计划（没有要紧的事）")
        return outcome
    expected = (len(animal_harvest) + len(harvest) + len(feeds)
                + sum(int(p.batches) for p in produces))
    gap = hv.DEFAULT_DELAY if delay is None else delay

    def adopt(part: Outcome) -> None:
        outcome.sent += part.sent
        outcome.paths += list(part.paths)
        outcome.reports += list(part.reports)
        outcome.errors += list(part.errors)
        outcome.lines += list(part.lines)

    def sub(targets) -> Preview:
        return Preview(action=preview.action, title=preview.title, targets=targets)

    # ⓪ 先收动物产物：产物到点后不会自己进仓库；不先收，后面「喂」也喂不上
    #    （动物还挂着未收的产物时状态是 stale，喂它等于白扣饲料）。
    if animal_harvest:
        _emit(sink, f"⓪ 收动物产物（{sum(p.count for p in animal_harvest)} 只 / "
                    f"{len(animal_harvest)} 条）…")
        part = _run_animal_harvest(sub(animal_harvest), ctx, sink=sink, sender=sender,
                                  delay=delay, timeout=timeout)
        adopt(part)
        if part.errors:
            outcome.ok = False
            return outcome
        if harvest or feeds or produces:
            time.sleep(gap)

    if harvest:
        _emit(sink, f"① 收饲料厂成品（{len(harvest)} 座）…")
        part = _run_factory_harvest(sub(harvest), ctx, sink=sink, sender=sender,
                                    delay=delay, timeout=timeout)
        adopt(part)
        if part.errors:
            outcome.ok = False
            return outcome
        if feeds or produces:
            time.sleep(gap)

    if feeds:
        _emit(sink, f"② 喂空闲动物（{sum(p.count for p in feeds)} 只 / {len(feeds)} 条）…")
        part = _run_animal_feed(sub(feeds), ctx, sink=sink, sender=sender,
                               delay=delay, timeout=timeout)
        adopt(part)
        if part.errors:
            outcome.ok = False
            return outcome
        if produces:
            time.sleep(gap)

    pots = [(produce, pot) for produce in produces for pot in range(int(produce.batches))]
    for index, (produce, pot) in enumerate(pots, 1):
        _emit(sink, f"③ 排产饲料 {index}/{len(pots)}：{produce.factory.name} ← "
                    f"{fa.label_of(produce.feed_id)} 第 {pot + 1}/{produce.batches} 锅…")
        part = _run_factory_produce(sub((produce.factory, produce.feed_id)), ctx, sink=sink,
                                    sender=sender, delay=delay, timeout=timeout)
        adopt(part)
        if part.errors:
            outcome.ok = False
            return outcome
        if index < len(pots) and gap:
            time.sleep(gap)

    outcome.ok = not outcome.errors and outcome.sent == expected
    return outcome


def _run_recover(preview: Preview, ctx: Context, *, sink=None, **_) -> Outcome:
    """补账：不发包，只把落盘响应按同一套回写逻辑补进库（幂等键去重）。"""
    outcome = Outcome(action=preview.action)
    for entry in preview.targets or []:
        family = entry["family"]
        if family == "crops-harvest":
            apply = hv.apply_harvest_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}"}
        elif family == "crops-plant":
            apply = pl.apply_plant_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}",
                      "item_id": entry["item_id"]}
        elif family == "factory-harvest":
            apply = fl.apply_factory_harvest_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}"}
        elif family == "factory-produce":
            apply = fl.apply_factory_produce_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}"}
        elif family == "factory-cancel":
            apply = fl.apply_factory_cancel_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}",
                      "product_id": entry.get("product_id")}
        elif family == "animals-feed":
            apply = fa.apply_feed_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}"}
        elif family == "animals-harvest":
            apply = fa.apply_harvest_response
            kwargs = {"source": entry["source"], "note": f"看板补账 {entry['path'].name}"}
        elif family == "order-query":
            _emit(sink, f"补账 {entry['path'].name}（订单板对齐）…")
            report = ol.apply_query(ctx.store, entry["doc"], at_ms=entry["ts"])
            outcome.reports.append(report)
            for line in report.lines():
                _emit(sink, "   " + line)
            _emit(sink, "   " + report.summary())
            if not report.ok:
                outcome.errors.append(f"{entry['path'].name}：{'；'.join(report.errors[:2])}")
            continue
        elif family in ("order-accomplish", "order-reward", "order-refuse"):
            # 订单的补账：幂等键里的 ts 就是文件名里的请求 ts，正好对得上
            func = {"order-accomplish": ol.apply_submit, "order-reward": ol.apply_reward,
                    "order-refuse": ol.apply_refuse}[family]
            _emit(sink, f"补账 {entry['path'].name}（{entry['source']}）…")
            report = func(ctx.store, entry["doc"], order_id=entry.get("order_id"),
                          note=f"看板补账 {entry['path'].name}", request_ts=entry["ts"])
            outcome.reports.append(report)
            for line in report.lines():
                _emit(sink, "   " + line)
            _emit(sink, "   " + report.summary())
            if not report.ok:
                outcome.errors.append(f"{entry['path'].name}：{'；'.join(report.errors[:2])}")
            continue
        else:
            continue
        _emit(sink, f"补账 {entry['path'].name}（{entry['source']}）…")
        report = apply(ctx.store, entry["doc"], **kwargs)
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"{entry['path'].name}：{'；'.join(report.errors[:2])}")
    outcome.ok = not outcome.errors and bool(outcome.reports)
    return outcome


def _run_factory_harvest(preview: Preview, ctx: Context, *, sink=None, sender=None,
                         delay: float | None = None, timeout: float | None = None) -> Outcome:
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    delay = hv.DEFAULT_DELAY if delay is None else delay
    send = sender or SENDER_OVERRIDE or fl.send_batch
    targets = list(preview.targets or [])
    for index, target in enumerate(targets, 1):
        # 每条**当场重取新 ts、重算签名**：绝不复用预演时的 ts
        batch = fl.plan_harvest(target, token=ctx.token, fv=ctx.fv)
        fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
        label = f"{target.name} #{target.id} {len(target.ready)} 锅"
        _emit(sink, f"[{index}/{len(targets)}] {label} ts={batch.ts} 发送中…")
        try:
            _req, response_text, status, payload, req_path, resp_path = send(
                batch, timeout=timeout, use_proxy=use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            outcome.errors.append(f"第 {index} 条请求失败（已停止，不重试）："
                                  f"{type(error).__name__}: {error}")
            return outcome
        outcome.sent += 1
        outcome.paths += [req_path, resp_path]
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            outcome.errors.append(f"第 {index} 条响应不是 JSON（HTTP {status}）："
                                  f"{str(payload)[:120]} —— 已停止，未回写数据库")
            return outcome
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            hint = fl.factory_result_note(code)
            # 20104 = 产品已不在队列（在游戏里/别处收过了）：把本地那条「完工待收」的
            # 幽灵产品清掉，界面就立刻不显示它，也不会再打注定被拒的请求。这不算致命错误，
            # 继续收这一轮的其它工厂。
            if int(code or 0) == 20104 and target.ready:
                stale = [p.get("product_id") for p in target.ready]
                removed = fl.prune_stale_products(ctx.store, factory_id=target.id,
                                                  product_ids=stale,
                                                  reason=f"收割被拒 {code}（{hint or '产品已不在队列'}）")
                outcome.lines.append(f"  已清掉 {removed} 条过期完工记录（{label}）")
                _emit(sink, f"  ⚠ {label}：{hint or '产品已不在队列'} —— 已清掉本地幽灵产品")
                if index < len(targets) and delay:
                    time.sleep(delay)
                continue
            # 20009「还没完工」：本地快照比服务端乐观（`left_time` 提前 1~3.5 分钟）。
            # 以前它让整轮判失败 → 退避 120s → 下一轮同一个值又「完工」→ 又打一发。
            # 现在把这批锅按到「算出来的完工时刻」之后，到点前连预演都不会挑它。
            # 与 20104 一样不算致命错误：本轮继续收别的厂。
            if int(code or 0) == 20009:
                held = fl.hold_harvest(ctx.store, list(target.ready or []))
                span = ", ".join(f"{pid}→{int((until - time.time() * 1000) / 1000)}s"
                                 for pid, until in list(held.items())[-3:])
                outcome.lines.append(f"  这几锅还没好，先按住（{span}）：{label}")
                _emit(sink, f"  ⏳ {label}：{hint or '还没完工'} —— 到点前不再收它")
                if index < len(targets) and delay:
                    time.sleep(delay)
                continue
            outcome.errors.append(f"第 {index} 条未被受理（HTTP {status} result={code}"
                                  f"{'，' + hint if hint else ''}）—— "
                                  f"已停止，不重试、未回写数据库；报文 {resp_path.name}")
            return outcome
        report = fl.apply_factory_harvest_response(ctx.store, response_doc,
                                                   source=f"{FACTORY_HARVEST_SOURCE}:{batch.ts}",
                                                   note=f"{label}（看板操作台）")
        outcome.reports.append(report)
        for line in report.lines():
            _emit(sink, "   " + line)
        _emit(sink, "   " + report.summary())
        if not report.ok:
            outcome.errors.append(f"第 {index} 条已被服务端受理，但数据库回写有报错："
                                  f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
        if index < len(targets) and delay:
            time.sleep(delay)
    outcome.ok = not outcome.errors and len(outcome.reports) == len(targets)
    return outcome


def _run_factory_produce(preview: Preview, ctx: Context, *, sink=None, sender=None,
                         delay: float | None = None, timeout: float | None = None) -> Outcome:
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    pair = preview.targets
    if not pair:
        outcome.errors.append("预演里没有排产计划")
        return outcome
    factory, item_id = pair
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    send = sender or SENDER_OVERRIDE or fl.send_batch
    batch = fl.plan_produce(factory, item_id, token=ctx.token, fv=ctx.fv)
    fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
    cfg = fl.product_config(item_id)
    _emit(sink, f"[1/1] {factory.name} #{factory.id} ← {cfg['name'] or item_id} "
                f"ts={batch.ts} 发送中…")
    try:
        _req, response_text, status, payload, req_path, resp_path = send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001
        outcome.errors.append(f"请求失败（不重试）：{type(error).__name__}: {error}")
        return outcome
    outcome.sent += 1
    outcome.paths += [req_path, resp_path]
    try:
        response_doc = json.loads(payload)
    except json.JSONDecodeError:
        outcome.errors.append(f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]} —— "
                              "已停止，未回写数据库")
        return outcome
    code = response_doc.get("result") if isinstance(response_doc, dict) else None
    if status != 200 or code != 1:
        outcome.errors.append(f"未被受理（HTTP {status} result={code}{('，' + hv.result_note(code)) if hv.result_note(code) else ''}）—— "
                              f"不重试、未回写数据库；报文 {resp_path.name}")
        return outcome
    report = fl.apply_factory_produce_response(ctx.store, response_doc,
                                               source=f"{FACTORY_PRODUCE_SOURCE}:{batch.ts}",
                                               note=f"{factory.name} #{factory.id}（看板操作台）")
    outcome.reports.append(report)
    for line in report.lines():
        _emit(sink, "   " + line)
    _emit(sink, "   " + report.summary())
    if not report.ok:
        outcome.errors.append(f"已被服务端受理，但数据库回写有报错："
                              f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
    outcome.ok = not outcome.errors and bool(outcome.reports)
    return outcome


def _run_factory_cancel(preview: Preview, ctx: Context, *, sink=None, sender=None,
                        delay: float | None = None, timeout: float | None = None) -> Outcome:
    """取消生产执行：一锅一条请求；470 响应不回显 product_id，回写锚点 = 请求里的 product_id。"""
    outcome = Outcome(action=preview.action)
    if ctx.store is None:
        outcome.errors.append("没有可用数据库（--no-db），不回写 —— 拒绝执行写操作")
        return outcome
    use_proxy = ctx.use_proxy
    timeout = ctx.timeout if timeout is None else timeout
    send = sender or SENDER_OVERRIDE or fl.send_batch
    factory, pid = preview.targets
    # 当场重取新 ts、重算签名；发之前再核一遍这锅还在队列里（防连点两下）
    live = fl.load_factories(ctx.store)
    current = next((f for f in live if f.id == factory.id), None)
    if current is None or not any(int(pl.num(p.get("product_id")) or 0) == pid
                                  for p in current.products):
        outcome.errors.append(f"product {pid} 已经不在工厂 {factory.id} 的队列里"
                              "（可能刚被收掉/取消过）—— 未发送任何请求")
        return outcome
    batch = fl.plan_cancel(current, pid, token=ctx.token, fv=ctx.fv)
    fl.verify_batch(batch, token=ctx.token, fv=ctx.fv)
    _emit(sink, f"[1/1] {factory.name} #{factory.id} ✕ product {pid} "
                f"ts={batch.ts} 发送中…")
    try:
        _req, response_text, status, payload, req_path, resp_path = send(
            batch, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
        outcome.errors.append(f"请求失败（已停止，不重试）：{type(error).__name__}: {error}")
        return outcome
    outcome.sent += 1
    outcome.paths += [req_path, resp_path]
    try:
        response_doc = json.loads(payload)
    except json.JSONDecodeError:
        outcome.errors.append(f"响应不是 JSON（HTTP {status}）：{str(payload)[:120]}"
                              " —— 已停止，未回写数据库")
        return outcome
    code = response_doc.get("result") if isinstance(response_doc, dict) else None
    if status != 200 or code != 1:
        outcome.errors.append(f"未被受理（HTTP {status} result={code}）—— "
                              f"不重试、未回写数据库；报文 {resp_path.name}")
        return outcome
    report = fl.apply_factory_cancel_response(ctx.store, response_doc, product_id=pid,
                                              source=f"{FACTORY_CANCEL_SOURCE}:{batch.ts}",
                                              note=f"{factory.name} #{factory.id}（看板操作台）")
    outcome.reports.append(report)
    for line in report.lines():
        _emit(sink, "   " + line)
    _emit(sink, "   " + report.summary())
    if not report.ok:
        outcome.errors.append(f"已被服务端受理，但数据库回写有报错："
                              f"{'；'.join(report.errors[:2])}（可用补账再入一次）")
    outcome.ok = not outcome.errors and bool(outcome.reports)
    return outcome


_RUNNERS = {
    "harvest.ripe": _run_harvest,
    "harvest.item": _run_harvest,
    "harvest.field": _run_harvest,
    "plant.all": _run_plant,
    "plant.field": _run_plant,
    "animal.feed": _run_animal_feed,
    "animal.feed.yard": _run_animal_feed,
    "animal.harvest": _run_animal_harvest,
    "animal.auto": _run_animal_auto,
    "animal.harvest.yard": _run_animal_harvest,
    "factory.harvest": _run_factory_harvest,
    "factory.harvest.one": _run_factory_harvest,
    "factory.produce": _run_factory_produce,
    "factory.cancel": _run_factory_cancel,
    "order.run": _run_order,
    "order.submit": _run_order,
    "order.reward": _run_order,
    "order.refuse": _run_order,
    "order.refresh": _run_order,
    "order.box": _run_order,
    "order.auto": _run_order,
    "order.cleanup": _run_order,
    "order.rule.save": _run_rule,
    "order.blacklist.add": _run_rule,
    "order.blacklist.remove": _run_rule,
    "warehouse.policy.save": _run_warehouse,
    "warehouse.policy.drop": _run_warehouse,
    "warehouse.seed": _run_warehouse,
    "warehouse.restock": _run_warehouse,
    "warehouse.sell": _run_warehouse,
    "recover.apply": _run_recover,
    "checkin.daily": _run_checkin,
    "checkin.refresh": _run_checkin,
    "checkin.tree": _run_checkin,
    "farm.signin": _run_farm_signin,
    "farm.giftbox": _run_farm_giftbox,
    "farm.ad": _run_farm_ad,
    "farm.nest": _run_farm_nest,
    "farm.market": _run_farm_market,
    "farm.market.keep": _run_farm_market_watch,
    "farm.market.watch": _run_farm_market_watch,
    "farm.npc": _run_farm_npc,
    "farm.npc.watch": _run_farm_npc_watch,
    "farm.train": _run_farm_train,
    "farm.train.watch": _run_farm_train_watch,
    "farm.train.load": _run_train_load,
    "farm.train.collect": _run_train_collect,
    "farm.panda": _run_farm_panda,
    "farm.panda.watch": _run_farm_panda_watch,
    "farm.panda.hire": _run_panda_hire,
    "farm.secretshop": _run_secretshop_auto,
    "farm.secretshop.query": _run_secretshop_query,
    "farm.secretshop.buy": _run_secretshop_buy,
    "farm.secretshop.watch": _run_secretshop_watch,
    "farm.secretshop.floors": _run_secretshop_watch,
    "farm.orchard.harvest": _run_orchard,
    "farm.orchard.revive": _run_orchard,
    "farm.orchard.request": _run_orchard,
    "farm.orchard.clean": _run_orchard,
    "farm.orchard.harvest_all": _run_orchard_all,
    "farm.hive.harvest": _run_hive,
    "farm.hive.harvest_all": _run_hive_all,
    "farm.hive.auto": _run_hive_all,
    "farm.fishery.fish": _run_fishery_fish,
    "farm.fishery.harvest": _run_fishery_harvest,
    "farm.fishery.auto": _run_fishery_auto,
}


def execute(preview: Preview, ctx: Context, *, sink=None, sender=None,
            delay: float | None = None, timeout: float | None = None,
            auto: bool = False) -> Outcome:
    """**执行入口**（唯一）：前置校验不过就一条都不发。

    2026-10-29 起这里还管三件事（都在**发第一个包之前**）：

    1. **新鲜度闸**（`lover_freshness`）：自动通道（`auto=True`）拿超过域阈值的数据
       就不许发 —— 蜂箱那次 100 vs 50 的教训；手动只提醒不挡（人是判官）；
    2. **写台账登记**（`lover_pending.begin`）：把「这次要动哪张表的哪一行、写前是什么值」
       记下来；超时之后靠新快照对账，而不是靠猜或盲目重试；
    3. 执行完再回填粗结论（`settle`）：一条没发 = `aborted`，受理 = `landed`，
       发了但不确定 = 留 `pending` 等对账。

    `sender` / `SENDER_OVERRIDE` 只给自检注入假发包函数 —— 生产路径永远是脚本里的
    `send_batch`（真发包），界面与 CLI 都走这一条路。
    """
    action_id = str(preview.action.get("id") or "")
    if action_id not in _RUNNERS:
        raise ActionError(f"不认识的操作：{action_id!r}")
    if preview.problems:
        outcome = Outcome(action=preview.action, aborted=True,
                          errors=list(preview.problems))
        for problem in preview.problems:
            _emit(sink, "✗ " + problem)
        _emit(sink, "已中止：没有发出任何请求。")
        return outcome
    if not preview.requests and not preview.local and action_id != "recover.apply":
        return Outcome(action=preview.action, aborted=True, errors=["没有要发的请求"])

    verdict = frh.check(action_id, getattr(ctx, "base_ms", 0), auto=auto)
    if verdict.blocked:
        outcome = Outcome(action=preview.action, aborted=True, errors=[verdict.message],
                          need_refresh=True)
        _emit(sink, "✗ " + verdict.message)
        _emit(sink, "已中止：没有发出任何请求。")
        return outcome
    if verdict.message:
        _emit(sink, "· " + verdict.message)      # 手动：只提醒，不挡

    ledger = lpd.begin(ctx, preview)             # 没登记过的动作返回 []
    outcome = _RUNNERS[action_id](preview, ctx, sink=sink, sender=sender, delay=delay,
                                  timeout=timeout)
    try:
        lpd.settle(getattr(ctx, "store", None), ledger, outcome)
    except Exception:  # noqa: BLE001 —— 记账失败不能改变「已经发出去」这个事实
        pass
    return outcome


# ============================================================================
# 七、CLI（与界面共用同一条路径；默认只预演）
# ============================================================================

def _print_preview(preview: Preview, *, raw: bool = True) -> None:
    print(f"动作：{preview.title}")
    for line in preview.lines:
        print("  " + line)
    for note_text in preview.notes:
        print("  · " + note_text)
    print(f"预期效果：")
    for line in preview.expected:
        print("  - " + line)
    if preview.problems:
        print("✗ 前置校验未通过（不会发出任何请求）：")
        for problem in preview.problems:
            print("  - " + problem)
    if preview.requests:
        print(f"将要发出 {len(preview.requests)} 条请求"
              f"（每条发送前**当场重取新 ts、重算签名**）：")
        for entry in preview.requests:
            print(f"── {entry['label']}")
            print(f"   明文 d = {entry['signing']}")
            print(entry["request_text"] if raw else f"   body = {entry['body']}")
    else:
        print("（没有要发的请求）")


def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    import lover_db

    parser = argparse.ArgumentParser(
        description="恋人空间 · 操作层（预演 / 执行收获与种植；默认只预演）")
    parser.add_argument("--list-actions", action="store_true", help="列出注册表里的全部操作")
    parser.add_argument("--preview", metavar="动作ID", help="只预演（不发包），如 harvest.ripe")
    parser.add_argument("--run", metavar="动作ID", help="执行动作；不加 --send 仍然只预演")
    parser.add_argument("--item-id", help="作物/产品 ID（plant.* / harvest.item / factory.produce 用）")
    parser.add_argument("--field-id", action="append", default=[], help="地块 ID（可重复）")
    parser.add_argument("--factory-id", help="工厂实例 ID（factory.* 用）")
    parser.add_argument("--product-id", help="产品实例 ID（factory.cancel 用）")
    parser.add_argument("--include-due", action="store_true", help="把「按墙钟已到期」也算成熟")
    parser.add_argument("--send", action="store_true", help="真的发送（默认只预演）")
    parser.add_argument("--refresh", action="store_true", help="执行前先发一次 panorama 取最新快照")
    parser.add_argument("--db", type=Path, default=lover_db.DEFAULT_DB, help="库文件")
    parser.add_argument("--no-db", action="store_true", help="不回写数据库（只发包）")
    parser.add_argument("--token", help="access_token；省略则读环境变量或当前账号的 token（config/accounts.json）")
    parser.add_argument("--fv", help=f"fv 版本号（默认 {credentials.DEFAULT_FV}）")
    parser.add_argument("--timeout", type=float, default=hv.DEFAULT_TIMEOUT)
    parser.add_argument("--delay", type=float, default=None, help="逐条发送间隔秒（收获用）")
    parser.add_argument("--use-proxy", action="store_true")
    parser.add_argument("--selftest", action="store_true", help="离线自检（临时库 + 假 sender，不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    if args.list_actions:
        for spec in ACTIONS:
            params = f"  参数：{'、'.join(spec['params'])}" if spec["params"] else ""
            mark = "✎ 写操作" if spec["write"] else "⤺ 只回写库"
            print(f"{spec['id']:16s} [{spec['group']}] {spec['title']}  ({mark}){params}")
            print(f"{'':18s}{spec['desc']}")
        return 0

    action_id = args.run or args.preview
    if not action_id:
        parser.print_help()
        return 0

    params: dict = {}
    if args.item_id:
        params["item_id"] = args.item_id
    if args.field_id:
        params["field_ids"] = list(args.field_id)
    if args.factory_id:
        params["factory_id"] = args.factory_id
    if args.product_id:
        params["product_id"] = args.product_id
    if args.include_due:
        params["include_due"] = True
    action = {"id": action_id, "params": params}

    try:
        ctx = load_context(args.db, refresh=args.refresh, token=args.token, fv=args.fv,
                           timeout=args.timeout, use_proxy=args.use_proxy,
                           db_enabled=not args.no_db)
    except SystemExit as exc:
        print(str(exc).strip())
        return 2
    try:
        preview = build_preview(ctx, action)
        _print_preview(preview)
        if not (args.run and args.send):
            print("\n[预演] 未发送。" + ("确认无误后加 --send。" if args.run else
                                       f"真跑用：--run {action_id} --send"))
            return 0 if preview.sendable else 2
        outcome = execute(preview, ctx, delay=args.delay, timeout=args.timeout)
        print("\n" + outcome.summary())
        if outcome.paths:
            print("落盘：" + "、".join(p.name for p in outcome.paths))
        return 0 if outcome.ok else 1
    finally:
        ctx.close()


# ============================================================================
# 八、离线自检（临时库 + 假 sender；不碰真库、不发包）
# ============================================================================

def selftest() -> int:
    """离线自检：把「预演 → 执行 → 回写 → 界面能读到」整条链路跑一遍。

    **不发包**：`execute(..., sender=fake)` 注入假发包函数，返回的是**构造的响应**，
    回写走的却是真脚本里的同一个 `apply_*_response()` —— 覆盖的是真路径。
    另外用 AST 检查本模块不引用 `post_raw`（结构性保证：预演路径发包是不可能的）。
    """
    import ast
    import tempfile

    import lover_db

    global OUT_DIR                      # 自检把「落盘目录」指到临时目录，不往真抓包目录里写东西
    real_out_dir = OUT_DIR

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    def unlink_tree(root: Path) -> None:
        for item in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            root.rmdir()
        except OSError:
            pass

    # ---- 结构性保证：这一层只在 _run_* 里发包，预演路径碰不到发包函数 ----
    src_text = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    # 订单脚本把「算请求」与「发包」分成了 `plan_batch` / `perform`（及其包装
    # `run_round` / `submit_orders` / `reward_orders` / `refuse_orders`），
    # 所以这些也一并算「发包函数」—— 保证它们同样只在 `_run_order` 里被调用。
    banned = {"send_batch", "post_raw", "build_signed_body",
              "perform", "run_round", "submit_orders", "reward_orders", "refuse_orders",
              "run_tasks", "sell_items", "send_sale"}
    users: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        hits = {sub.attr for sub in ast.walk(node) if isinstance(sub, ast.Attribute)
                and sub.attr in banned}
        if hits:
            users[node.name] = hits
    check("只有 _run_* 执行函数引用发包函数（预演路径不可能发包）",
          bool(users) and all(name.startswith("_run_") for name in users)
          and {"_run_harvest", "_run_plant", "_run_animal_feed", "_run_animal_harvest",
               "_run_factory_harvest", "_run_factory_produce",
               "_run_factory_cancel", "_run_order", "_run_warehouse"} <= set(users),
          str(sorted(users)))
    check("操作层不自造请求拼装（不引用脚本里的签名函数，直接调 plan_batch）",
          "build_signed_body" not in {sub.attr for sub in ast.walk(tree)
                                      if isinstance(sub, ast.Attribute)},
          "plan_batch 已经是取过证的那条路")

    # ---- 临时库：拿真报文当底子，造出「一块成熟地 + 若干空地」----
    import welove520 as viewer_mod

    source = viewer_mod.resolve_source(None)
    base_doc, meta = lover_db.read_report(source)

    tmp = Path(tempfile.mkdtemp(prefix="lover_actions_selftest_"))
    OUT_DIR = tmp / "out"                # 假 sender 的落盘目录 = 临时目录
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        store = lover_db.Store(tmp / "actions.sqlite3")
        patch = json.loads(json.dumps(base_doc))
        fields = None
        for message in patch.get("messages") or []:
            if isinstance(message.get("fields"), list):
                fields = message["fields"]
                break
        check("源报文里有 fields 段", bool(fields))
        # 前两块造成成熟地（甘蔗 / 小麦），其余全清空 —— 两种作物各一条请求 + 一片空地
        for index, row in enumerate(fields[:8]):
            if index == 0:
                row.update({"plant_item_id": 201004, "plant_time": 1792137721636,
                            "left_time": -1234})
            elif index == 1:
                row.update({"plant_item_id": 201001, "plant_time": 1792137721636,
                            "left_time": 0})
            else:
                row.update({"plant_item_id": -1, "plant_time": -1})
                row.pop("left_time", None)
        # 动物：把第一座栏的动物造成「空闲可喂」，并给仓库塞 203001 鸡饲料（喂养自检用）
        yards_msg = next((m for m in patch.get("messages") or []
                          if isinstance(m.get("yards"), list)), None)
        check("源报文里有 yards 段", yards_msg is not None)
        seeded_animals: list[int] = []
        seeded_ready: list[int] = []
        if yards_msg is not None and yards_msg["yards"]:
            animals_in_yard = yards_msg["yards"][0].get("animals") or []
            for animal in animals_in_yard[:2]:
                animal.update({"last_feed_time": -1, "product_status": 0, "left_time": -1})
                seeded_animals.append(int(animal.get("animal_id")))
            # 第 3 只造成「有产物待收」，收货自检用（ready：product_status=1）
            if len(animals_in_yard) >= 3:
                animals_in_yard[2].update({"last_feed_time": 1792137000000,
                                           "product_status": 1, "left_time": -1000})
                seeded_ready.append(int(animals_in_yard[2].get("animal_id")))
        house_msg = next((m for m in patch.get("messages") or []
                          if isinstance(m.get("warehouses"), list)), None)
        if house_msg is not None:
            for house in house_msg["warehouses"]:
                if int(house.get("category") or 0) == 2:
                    house.setdefault("items", []).append({"item_id": 203001, "count": 5})
                    # 砍伐工具：绑定园艺刀 901007（万能，客户端 tryCut 的第一步就用它）
                    house["items"].append({"item_id": 901007, "count": 2})
                    break
        # 果树 / 花丛：果园花圃（farm_terrain）两种地形各造几条 ——
        # 一棵可收、一棵收满枯萎（可复活）、一丛枯竭（可复活）
        _tnow = int(time.time() * 1000)
        tree_ready = {"id": 9001, "item_id": 106001, "x": 3, "y": 4, "rotate": 0,
                      "product_status": 0, "left_time": 3_600_000,
                      "produce_start_time": _tnow - 20 * 3_600_000,
                      "collect_count": 1, "revive_count": 0, "revive_status": 3}
        # 收完 3 次枯萎：`revive_count` **仍是 0**（2026-10-30 文档抓包「收了三次后枯萎的」原样）
        tree_dead = {"id": 9002, "item_id": 106001, "x": 3, "y": 6, "rotate": 0,
                     "product_status": 0, "left_time": 107976851,
                     "produce_start_time": _tnow - 20 * 3_600_000,
                     "collect_count": 3, "revive_count": 0, "revive_status": 0}
        bush_dead = {"id": 9003, "item_id": 108001, "x": 5, "y": 5, "rotate": 0,
                     "collect_count": 0, "last_collect_time": _tnow - 3_600_000,
                     "revive_count": 0, "revive_status": 0}
        # 蜂箱（2026-10-29 抓包同形）：一只满箱 100、一只空箱
        hive_full = {"id": 9101, "item_id": 107001, "x": 16, "y": 30, "rotate": 0,
                     "level": 0, "collect_count": 100, "bee_count": 3,
                     "time": 1745564773126, "build_status": 0}
        hive_empty = dict(hive_full, id=9102, x=18, collect_count=0)
        if fields is not None:
            holder = next(m for m in patch.get("messages") or [] if m.get("fields") is fields)
            holder["fruit_trees"] = [tree_ready, tree_dead]
            holder["flower_bushes"] = [bush_dead]
            holder["beehives"] = [hive_full, hive_empty]
        check("补丁里有果树 / 花丛段（果园花圃自检的底子）",
              bool((holder if fields is not None else {}).get("fruit_trees")),
              "没有 fields 段就造不出地形")
        store.save_snapshot(patch, meta, source="selftest", kind="selftest")
        store.close()

        ctx = load_context(tmp / "actions.sqlite3", token="selftest-token", fv="3091")
        check("上下文能读库（毫秒级、不发包）", bool(ctx.rows) and ctx.base_ms > 0,
              f"{len(ctx.rows)} 行 / base_ms={ctx.base_ms}")

        # ---- 注册表 ↔ 预演器/执行器 必须一一对上（新增动作忘了登记会在这里炸）----
        check("每个注册动作都有预演器", all(a["id"] in _PREPARERS for a in ACTIONS),
              str([a["id"] for a in ACTIONS if a["id"] not in _PREPARERS]))
        check("每个注册动作都有执行器", all(a["id"] in _RUNNERS for a in ACTIONS),
              str([a["id"] for a in ACTIONS if a["id"] not in _RUNNERS]))
        check("动作 id 无重复", len({a["id"] for a in ACTIONS}) == len(ACTIONS))
        check("动作 id 都是 `族.动作` 形式", all("." in a["id"] for a in ACTIONS))
        try:
            build_preview(ctx, {"id": "nope.nope"})
            check("不认识的动作为报错", False)
        except ActionError as exc:
            check("不认识的动作为报错", "不认识的操作" in str(exc), str(exc))

        # ---- 操作行：界面按钮全部由它生成 ----
        rows = ops_rows(ctx)
        check("操作行：一键区两行（收获 + 种植）", len(rows["bulk"]) == 2, str(len(rows["bulk"])))
        check("操作行：工厂一键收完工单独一组", len(rows["factory"]) == 1,
              str(len(rows["factory"])))
        check("操作行：成熟地块各一行", len(rows["harvest"]) == len(ripe_rows(ctx)),
              f'{len(rows["harvest"])} vs {len(ripe_rows(ctx))}')
        check("操作行：空地块各一行", len(rows["plant"]) == len(empty_rows(ctx)),
              f'{len(rows["plant"])} vs {len(empty_rows(ctx))}')
        all_factories = factory_rows(ctx)
        feed_factories = [f for f in all_factories if fa.is_feed_factory(f.item_id)]
        factories = [f for f in all_factories if not fa.is_feed_factory(f.item_id)]
        _fac_card_keys = {str(row["card"]["key"]) for row in rows["factory_rows"]}
        check("操作行：一座厂一张卡片（唯一卡片 key = 工厂数；2026-10-31 起一座厂多行）",
              len(rows["factory"]) == 1
              and len(_fac_card_keys) == len(factories[:40])
              and len(rows["factory_rows"]) > len(_fac_card_keys),
              f'{len(rows["factory_rows"])} 行 / {len(_fac_card_keys)} 卡 vs {len(factories)} 座')
        check("操作行：卡首行是「工厂信息」（队列占用 / 空位都在这行）",
              all(next(row for row in rows["factory_rows"]
                       if str(row["card"]["key"]) == card_key)["caption"] == "工厂信息"
                  for card_key in _fac_card_keys),
              str(sorted(_fac_card_keys)[:5]))
        check("操作行：每个队列槽位一行（在产/完工带 product 实例，空槽带产品下拉）",
              all(("product " in row["hint"]) or row["inputs"]
                  for row in rows["factory_rows"]
                  if str(row["caption"]).startswith("队列 ")),
              str([row["hint"] for row in rows["factory_rows"]
                   if str(row["caption"]).startswith("队列 ")][:4]))
        check("操作行：饲料厂从工厂页摘出去（卡片 key 里没有饲料厂实例）",
              all(card_key not in {str(f.id) for f in feed_factories}
                  for card_key in _fac_card_keys),
              str(sorted(_fac_card_keys)[:5]))
        check("操作行：饲料厂单独成组（唯一卡片 key = 饲料厂数）",
              len(rows["feed_factory"]) == (1 if feed_factories else 0)
              and len({str(row["card"]["key"]) for row in rows["feed_factory_rows"]})
              == len(feed_factories[:40]),
              f'{len(rows["feed_factory_rows"])} vs {len(feed_factories)}')
        check("操作行：每张厂卡片都带 card 元数据（渲染层据此画卡片头）",
              all(row.get("card") and row["card"].get("key")
                  and row["card"].get("title") and (row["card"].get("tag") or {}).get("text")
                  for row in rows["factory_rows"]),
              str([row.get("card") for row in rows["factory_rows"]][:2]))
        check("操作行：同一张卡片里的按钮都钉在这座工厂的 factory_id 上",
              all(int(want) == int(str(row["card"]["key"]))
                  for row in rows["factory_rows"] for want in
                  {b["action"]["params"].get("factory_id") for b in row["buttons"]} - {None}))
        check("操作行：取消按钮全是 factory.cancel 且带 product_id",
              all(b["action"]["id"] == "factory.cancel"
                  and b["action"]["params"].get("product_id")
                  for row in rows["factory_rows"]
                  for b in row["buttons"] if b["action"]["id"] == "factory.cancel"))
        check("操作行：能排产的卡片都带产品下拉且有默认值",
              all(row["inputs"] and row["inputs"][0]["value"]
                  for row in rows["factory_rows"]
                  if any(b["action"]["id"] == "factory.produce" for b in row["buttons"])))
        check("操作行的 key 唯一（热更新按它判行是否还在）",
              len({r["key"] for group in (rows["bulk"], rows["harvest"], rows["plant"],
                                          rows["factory"], rows["factory_rows"])
                   for r in group})
              == len(rows["harvest"]) + len(rows["plant"]) + len(rows["factory_rows"]) + 3)
        check("每个按钮都带规范化的 action（渲染层不认识动作）",
              all("id" in b["action"] and "params" in b["action"]
                  for group in (rows["bulk"], rows["harvest"], rows["plant"],
                                rows["factory"], rows["factory_rows"])
                  for row in group for b in row["buttons"]))
        check("种植行都带作物下拉且有默认值",
              all(row["inputs"] and row["inputs"][0]["value"] for row in rows["plant"]))
        options = crop_options(ctx)
        check("作物下拉里能查到甘蔗 201004",
              any(o["value"] == "201004" for o in options), str(len(options)))
        check("作物下拉标注了金币/生长时长（不是光秃秃一个 ID）",
              all("金币/块" in o["label"] and "生长" in o["label"] for o in options))

        # ---- 预演：收获 ----
        preview = build_preview(ctx, {"id": "harvest.ripe"})
        check("收获预演：选出 2 块地 → 2 条请求（按作物分组）",
              len(preview.targets) == 2 and len(preview.requests) == 2,
              str([(t.item_id, len(t.rows)) for t in preview.targets]))
        check("收获预演：前置校验通过", not preview.problems, str(preview.problems))
        check("收获预演：可以发（sendable）", preview.sendable)
        check("收获预演：请求原文里 token 已打码",
              "selftest-token" not in preview.request_text())
        check("收获预演：请求体是抓包同构的 k=v（含 item_id/farmland_ids/ts/sig）",
              all(all(k in entry["body"] for k in ("item_id=", "farmland_ids=", "ts=", "sig="))
                  for entry in preview.requests))
        check("收获预演：预期效果说明了「变空地 / 入库 / 经验」",
              any("空地" in line for line in preview.expected)
              and any("经验" in line for line in preview.expected))
        # 「每条请求各自新取 ts」的本意是**绝不复用旧 ts**；同一毫秒内算出的两条
        # 天然会相同（预演本来就不发包，执行时会逐条重算），所以这里按「都是此刻」判。
        now_ms = int(time.time() * 1000)
        check("收获预演：每条请求的 ts 都是此刻新取的（不是快照/旧报文里的）",
              all(now_ms - 10_000 <= entry["ts"] <= now_ms + 10_000
                  for entry in preview.requests),
              str([entry["ts"] for entry in preview.requests]))

        single = build_preview(ctx, {"id": "harvest.field",
                                     "params": {"field_ids": [str(fields[0]["id"])]}})
        check("逐块收获预演：只挑那一块",
              len(single.targets) == 1 and len(single.targets[0].rows) == 1)
        growing_id = str(fields[2]["id"])          # 这块是空地
        bad = build_preview(ctx, {"id": "harvest.field", "params": {"field_ids": [growing_id]}})
        check("逐块收获预演：空地块 → 有前置问题、不可发",
              bool(bad.problems) and not bad.sendable, str(bad.problems[:1]))

        # ---- 预演：种植（含「没选作物」「没空地」两个拒绝路径）----
        plant_preview = build_preview(ctx, {"id": "plant.all",
                                            "params": {"item_id": "201004"}})
        expected_pick = min(len(empty_rows(ctx)), pl.DEFAULT_MAX_FIELDS)
        want_counts = [12] * (expected_pick // 12) + ([expected_pick % 12] if expected_pick % 12 else [])
        got_plans = list(plant_preview.targets)
        check("种植预演：空地按每条最多 12 块分批（#21685 同款 12+5）",
              sum(p.count for p in got_plans) == expected_pick
              and [p.count for p in got_plans] == want_counts
              and len(plant_preview.requests) == len(got_plans),
              f"{[p.count for p in got_plans]} vs {expected_pick}")
        check("种植预演：前置校验通过", not plant_preview.problems, str(plant_preview.problems))
        check("种植预演：farmlands 是紧凑 JSON（无空格、键序 id,last_interval,x,y）",
              '"id":' in plant_preview.requests[0]["body"]
              and ", " not in plant_preview.requests[0]["body"].split("farmlands=")[1],
              plant_preview.requests[0]["body"][-160:])
        check("种植预演：last_interval 恒为 1",
              sum(req["body"].count('"last_interval":1')
                  for req in plant_preview.requests) == expected_pick,
              [req["body"].count('"last_interval":1') for req in plant_preview.requests])
        check("种植预演：预期效果写明金币花费",
              any("金币" in line for line in plant_preview.expected))
        empty_preview = build_preview(ctx, {"id": "plant.all", "params": {}})
        check("种植预演：没选作物 → 拒绝（不可发）",
              not empty_preview.sendable and any("作物" in p for p in empty_preview.problems),
              str(empty_preview.problems))
        stored = build_preview(ctx, {"id": "plant.field",
                                     "params": {"item_id": "201004",
                                                "field_ids": [str(fields[0]["id"])]}})
        check("种植预演：往已种着的地块种 → 拒绝（不可发）",
              not stored.sendable, str(stored.problems[:1]))

        # ---- 执行：前置不过 → 一条都不发（连假 sender 都不该被调用）----
        calls = {"n": 0}

        def forbidden(batch, **kwargs):
            calls["n"] += 1
            raise AssertionError("前置校验没过却发了包")

        outcome = execute(bad, ctx, sender=forbidden, sink=lambda _t: None)
        check("执行：前置校验不过 → 中止且一条都不发",
              outcome.aborted and calls["n"] == 0 and not outcome.ok, str(calls))
        check("执行：中止结果里带着原因", bool(outcome.errors), str(outcome.errors))

        # ---- 执行：注入假 sender，跑真回写 ----
        harvested = {"ids": [int(fields[0]["id"]), int(fields[1]["id"])]}

        def fake_harvest(batch, **kwargs):
            ts = batch.ts
            body = {"result": 1, "messages": [
                {"warehouses": [{"category": 1, "items_inc": [
                    {"item_id": batch.target.item_id, "count": len(batch.target.rows)}]}],
                 "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
                {"op_time": ts, "ids": batch.target.ids, "msg_type": 6, "adAccelerate": 0},
                {"op_time": ts, "exp_inc": 4 * len(batch.target.rows), "msg_type": 103,
                 "farm_id": "SELFTEST"},
            ]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = OUT_DIR / f"crops-harvest-{ts}-{batch.target.item_id}.resp.txt"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        lines: list[str] = []
        outcome = execute(preview, ctx, sender=fake_harvest, sink=lines.append, delay=0)
        check("执行：两条请求都发出去并回写成功",
              outcome.ok and outcome.sent == 2 and len(outcome.reports) == 2,
              outcome.summary())
        check("执行：进度回显里有每条的 ts 与回写摘要",
              any("ts=" in line for line in lines) and any("已回写数据库" in line for line in lines),
              str(lines[:3]))
        after = store_rows(ctx, "farm_field")
        gone = [r for r in after if int(r["id"]) in harvested["ids"]]
        check("执行：回写后那两块地真的变成空地",
              gone and all(int(r["plant_item_id"]) == -1 for r in gone), str(gone[:1]))
        check("执行：收获被服务端受理 → 流水入账 2 条",
              len(ctx.store.harvest_log(limit=10)) == 2, str(len(ctx.store.harvest_log(limit=10))))
        check("执行：仓库按响应增量入库",
              int((ctx.store.table_rows("farm_warehouse_item",
                                        where={"category": 1, "item_id": 201004})
                   or [{"count": 0}])[0].get("count") or 0) >= 1)

        # ---- 补账：扫落盘响应（幂等键比对）→ 不发包也能回写 ----
        # 刚发过的那两条已经入账，会被幂等键过滤掉；再造一份「发出去过但没入账」的
        fake_ts = 1792199900000
        fake_field = int(fields[3]["id"])
        ctx.store.update_row("farm_field", {"id": fake_field},
                             {"plant_item_id": 201004, "plant_time": 1792137721636,
                              "left_time": -5}, endpoint="selftest", status="applied",
                             note="补账自检：先把这块地造成成熟状态")
        resp_body = {"result": 1, "messages": [
            {"warehouses": [{"category": 1, "items_inc": [{"item_id": 201004, "count": 3}]}],
             "op_time": fake_ts, "msg_type": 102, "farm_id": "SELFTEST"},
            {"op_time": fake_ts, "ids": [fake_field], "msg_type": 6, "adAccelerate": 0},
            {"op_time": fake_ts, "exp_inc": 4, "msg_type": 103, "farm_id": "SELFTEST"},
        ]}
        (OUT_DIR / f"crops-harvest-{fake_ts}-201004.resp.txt").write_text(
            "HTTP/1.1 200 OK\n\n" + json.dumps(resp_body, ensure_ascii=False), encoding="utf-8")
        recovery = build_preview(ctx, {"id": "recover.apply"})
        check("补账预演：只列出「没入过账」的那一份（已入账的被幂等键挡掉）",
              len(recovery.targets or []) == 1
              and recovery.targets[0]["source"] == f"crops-harvest:{fake_ts}",
              str([e["source"] for e in (recovery.targets or [])]))
        check("补账预演：不发任何请求（requests 为空）", not recovery.requests)
        recovered = execute(recovery, ctx, sender=forbidden, sink=lambda _t: None)
        check("补账执行：不发包就能回写（落盘响应就是唯一输入）",
              recovered.ok and recovered.sent == 0, recovered.summary())
        check("补账执行：那块地按响应变成空地",
              int(store_rows(ctx, "farm_field")[0].get("plant_item_id") or 0) in (-1, 201004))
        after_recover = {int(r["id"]): r for r in store_rows(ctx, "farm_field")}
        check("补账执行：目标地块已变空地",
              int(after_recover[fake_field]["plant_item_id"]) == -1,
              str(after_recover[fake_field]))
        again = build_preview(ctx, {"id": "recover.apply"})
        check("补账：回写过的响应不会再被列出一次（重复执行不会重复加账）",
              not again.targets and bool(again.problems), str(again.lines[:1]))

        # ---- 执行链路复用脚本函数（不是自造），且失败即停 ----
        calls["n"] = 0

        def boom(batch, **kwargs):
            calls["n"] += 1
            raise OSError("SELFTEST 断网")

        replant = build_preview(ctx, {"id": "plant.all", "params": {"item_id": "201004"}})
        failed = execute(replant, ctx, sender=boom, sink=lambda _t: None, delay=0)
        check("执行：发包异常 → 失败即停、不重试、不回写",
              not failed.ok and calls["n"] == 1 and not failed.reports, failed.summary())
        check("执行：报错是人话（含错误类型与消息）",
              any("断网" in e for e in failed.errors), str(failed.errors))

        # ---- 种植：真回写（假 sender，响应结构与抓包同构）----
        def fake_plant(batch, **kwargs):
            ts = batch.ts
            farmlands = [{"left_time": 1800000, "plant_source": 1, "x": int(r["x"]),
                          "y": int(r["y"]), "id": int(r["id"])} for r in batch.plan.rows]
            body = {"result": 1, "messages": [
                {"item_id": batch.plan.item_id, "op_time": ts, "farmlands": farmlands,
                 "msg_type": 5, "adAccelerate": 0},
                {"op_time": ts, "gold_cost": 2 * len(farmlands), "msg_type": 103,
                 "farm_id": "SELFTEST"},
            ]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = OUT_DIR / f"crops-plant-{ts}-{batch.plan.item_id}.resp.txt"
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        gold_before = ctx.wallet
        planted_total = sum(p.count for p in replant.targets)
        planted = execute(replant, ctx, sender=fake_plant, sink=lambda _t: None, delay=0)
        check("种植执行：回写成功", planted.ok and planted.reports[0].applied,
              planted.summary())
        rows_after = store_rows(ctx, "farm_field")
        planted_now = [r for r in rows_after if int(r["plant_item_id"] or 0) == 201004
                       and int(r["left_time"] or 0) == 1800000]
        check("种植执行：挑中的空地都种上了甘蔗且 left_time=1800000",
              len(planted_now) == planted_total,
              f"{len(planted_now)} vs {planted_total}")
        check("种植执行：金币按响应 gold_cost 扣除（2×块数）",
              ctx.wallet is None or gold_before is None
              or ctx.wallet == gold_before - 2 * planted_total,
              f"{gold_before} → {ctx.wallet}")
        check("种植执行：流水按块数入账",
              len(ctx.store.plant_log(limit=50)) == planted_total,
              str(len(ctx.store.plant_log(limit=50))))
        check("执行后没有残留 mutation（改动全部 applied）",
              not ctx.store.pending_mutations(), str(len(ctx.store.pending_mutations())))

        # ---- 动物喂养：本地校验（品种链 / 饲料库存 / 动物状态）→ 预演 → 执行 → 回写 ----
        rows = ops_rows(ctx)
        check("操作行：动物一键喂养单独一组", len(rows["animal"]) == 1, str(len(rows["animal"])))
        check("操作行：每座栏一行（逐栏喂养）",
              len(rows["animal_rows"]) == len(store_rows(ctx, "farm_yard")),
              f"{len(rows['animal_rows'])} vs {len(store_rows(ctx, 'farm_yard'))}")
        feed_preview = build_preview(ctx, {"id": "animal.feed", "params": {}})
        check("喂养预演：空闲动物 → 1 条请求（母鸡 → 产物 202001）",
              feed_preview.sendable and len(feed_preview.requests) == 1
              and len(feed_preview.targets) == 1,
              f"{feed_preview.summary()} ｜ {feed_preview.problems[:1]}")
        check("喂养预演：请求里只有产物 ID，**没有饲料字段**",
              "item_id=202001" in feed_preview.requests[0]["body"]
              and "203001" not in feed_preview.requests[0]["body"],
              feed_preview.requests[0]["body"][:140])
        check("喂养预演：预期里写明每只吃什么饲料、共多少份",
              any("203001" in line and "×" in line for line in feed_preview.expected),
              str(feed_preview.expected[:2]))
        check("喂养预演：请求按物种分桶（一只请求只含一个物种）",
              all(len({int(a["animal_item_id"]) for a in plan.animals_rows}) == 1
                  for plan in feed_preview.targets))

        def fake_feed(batch, **kwargs):
            ts = batch.ts
            grouped: dict[int, list[int]] = {}
            for animal in batch.plan.animals_rows:
                grouped.setdefault(int(animal["yard_id"]), []).append(int(animal["animal_id"]))
            body = {"result": 1, "messages": [
                {"op_time": ts, "yards": [
                    {"id": yard, "animals": [{"animal_id": aid, "last_feed_time": ts}
                                             for aid in ids]} for yard, ids in grouped.items()],
                 "msg_type": 7, "adAccelerate": 0},
                {"warehouses": [{"category": 2, "items_cost": [
                    {"item_id": batch.plan.feed_id, "count": batch.plan.feed_need}]}],
                 "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
            ]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = OUT_DIR / f"animals-feed-{ts}-{batch.plan.product_id}.resp.txt"
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        fed = execute(feed_preview, ctx, sender=fake_feed, sink=lambda _t: None, delay=0)
        check("喂养执行：回写成功", fed.ok and fed.reports[0].applied, fed.summary())
        fed_rows = [r for r in store_rows(ctx, "farm_yard_animal")
                    if int(r["animal_id"]) in seeded_animals]
        check("喂养执行：那两只动物的 last_feed_time 已按响应写回（且 left_time 已算）",
              fed_rows and all(int(r["last_feed_time"]) > 0 and r["left_time"] is not None
                               for r in fed_rows), str(fed_rows[:1]))
        check("喂养执行：饲料按响应的 items_cost 实扣（5 → 3）",
              int((store_rows(ctx, "farm_warehouse_item", where={"category": 2,
                                                                 "item_id": 203001})
                   or [{"count": -1}])[0]["count"]) == 5 - len(seeded_animals),
              str(store_rows(ctx, "farm_warehouse_item", where={"item_id": 203001})))
        check("喂养执行：animal_log 按只入账",
              len(ctx.store.animal_log(limit=10)) == len(seeded_animals),
              str(len(ctx.store.animal_log(limit=10))))
        check("操作流水合并里有「动物喂养」",
              any(row and row[0] == "动物喂养" for row in action_log_rows(ctx)),
              str(action_log_rows(ctx)[:1]))

        # 再预演：那两只已经在生产 → 一只都不挑（状态闸门）
        busy = build_preview(ctx, {"id": "animal.feed", "params": {}})
        check("刚喂过的动物不会再被挑中 → 预演直接判定「没有空闲动物」",
              not busy.sendable and any("没有空闲" in p for p in busy.problems),
              str(busy.problems[:1]))

        def forbidden_feed(batch, **kwargs):
            raise AssertionError("本地校验没过却发了喂养请求")

        aborted_feed = execute(busy, ctx, sender=forbidden_feed, sink=lambda _t: None)
        check("喂养执行：预演不过 → 中止且一条都不发",
              aborted_feed.aborted and not aborted_feed.ok, aborted_feed.summary())

        # 造成「有空闲动物但饲料不够」→ 本地校验必须报出缺多少（这是「请求不带饲料」的正面兜底）
        ctx.store.update_row("farm_yard_animal", {"animal_id": seeded_animals[0]},
                             {"last_feed_time": -1, "product_status": 0},
                             endpoint="selftest", status="applied", note="自检：造成可喂")
        ctx.store.update_row("farm_warehouse_item", {"category": 2, "item_id": 203001},
                             {"count": 0}, endpoint="selftest", status="applied",
                             note="自检：掏空饲料")
        poor = build_preview(ctx, {"id": "animal.feed", "params": {}})
        check("饲料不足 → 本地校验拦住并写明差多少",
              not poor.sendable and any("饲料不够" in p and "差" in p for p in poor.problems),
              str(poor.problems[:1]))
        check("饲料不足时执行也被中止（一条都不发）",
              execute(poor, ctx, sender=forbidden_feed, sink=lambda _t: None).aborted)

        # ---- 自动喂养一轮：饲料 0 → 不硬喂，改去饲料厂排产（**一锅 3 份**）----
        # 自动一轮现在会**先收动物产物**；为了把「饲料 0 → 排产」这条测干净，
        # 先把待收的那只临时改成「生产中」，测完（含下面 auto2）再恢复成待收。
        def _toggle_ready(on: bool) -> None:
            for aid in seeded_ready:
                ctx.store.update_row(
                    "farm_yard_animal", {"animal_id": aid},
                    {"product_status": 1 if on else 0,
                     "last_feed_time": 1792137000000 if on else int(time.time() * 1000),
                     "left_time": -1000 if on else 600000},
                    endpoint="selftest", status="applied",
                    note="自检：切换待收 / 生产中")

        # 其余「已到点（stale）」的动物也得先搁置：自动一轮现在会收它们，
        # 不然「请求数 = 锅数」这条断言永远对不上。原值留下，自检末尾还原。
        _parked: list[dict] = []
        _now_ms = int(time.time() * 1000)
        for _row in ctx.store.table_rows("farm_yard_animal"):
            if fa.animal_state(_row, now_ms=_now_ms) == fa.ST_IDLE:
                continue
            if int(_row.get("animal_id") or 0) in seeded_ready:
                continue
            _parked.append({k: _row.get(k) for k in
                            ("animal_id", "last_feed_time", "product_status", "left_time")})
        for _keep in _parked:
            ctx.store.update_row("farm_yard_animal", {"animal_id": _keep["animal_id"]},
                                 {"last_feed_time": _now_ms, "product_status": 0,
                                  "left_time": 600000},
                                 endpoint="selftest", status="applied",
                                 note="自检：其余动物先搁置（免得自动一轮去收）")

        _toggle_ready(False)
        auto_prev = build_preview(ctx, {"id": "animal.auto", "params": {}})
        auto_plan = auto_prev.targets if isinstance(auto_prev.targets, dict) else {}
        auto_feeds = list(auto_plan.get("feeds") or [])
        auto_pots = list(auto_plan.get("produces") or [])
        check("自动喂养预演：饲料 0 时一只都不硬喂，全部改成排产",
              auto_prev.sendable and not auto_feeds and bool(auto_pots),
              auto_prev.summary() + " " + str(auto_prev.problems[:1]))
        check("自动喂养预演：排产按「一锅 3 份」折算（total = 锅数×3 ≥ 缺口）",
              all(p.yield_per == 3 and p.total == p.batches * 3 and p.total >= p.need
                  for p in auto_pots),
              str([(p.feed_id, p.need, p.batches, p.total) for p in auto_pots]))
        want_pots = sum(int(p.batches) for p in auto_pots)
        check("自动喂养预演：一条请求 = 一锅（请求数 = 锅数，不是「一个饲料一条」）",
              len(auto_prev.requests) == want_pots,
              f"{len(auto_prev.requests)} 条 vs {want_pots} 锅")

        wheat_before = int((store_rows(ctx, "farm_warehouse_item",
                                      where={"category": 1, "item_id": 201001})
                            or [{"count": 0}])[0].get("count") or 0)
        produce_calls: list = []

        def fake_auto_produce(batch, **kwargs):
            """只处理 factory/produce：排产回写（msg 9 入队 + msg 102 扣原料）。"""
            if getattr(batch, "endpoint", "") != "factory/produce":
                raise AssertionError(f"自动喂养只该发排产，实际发了 {batch.endpoint}")
            ts = batch.ts
            item_id = int(batch.item_id)
            produce_calls.append(item_id)
            mats = [{"item_id": m["id"], "count": m["count"]}
                    for m in fl.product_config(item_id)["material"]]
            body = {"result": 1, "messages": [
                {"product_item_id": item_id, "produce_status": 0, "op_time": ts,
                 "products": [{"left_time": 300000, "item_id": item_id,
                               "product_id": 910000000 + len(produce_calls),
                               "onBoard": 0, "onBoardIndex": 0, "doubleCollect": 0,
                               "produce_start_time": ts, "time": ts}],
                 "factory_id": batch.factory_id, "temp_capacity_end_times": [],
                 "product_id": 0, "board_quantity": 0, "msg_type": 9},
                {"warehouses": [{"items_cost": mats, "category": 1}],
                 "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"}]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = OUT_DIR / f"factory-produce-{ts}.resp.txt"
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        auto_done = execute(auto_prev, ctx, sender=fake_auto_produce, sink=lambda _t: None,
                            delay=0)
        check("自动喂养执行：逐锅发排产、全部受理并回写",
              auto_done.ok and len(produce_calls) == want_pots,
              f"{len(produce_calls)}/{want_pots} ｜ {auto_done.errors[:1]}")
        queue = [r for r in store_rows(ctx, "farm_factory_product")
                 if int(r.get("item_id") or 0) in {p.feed_id for p in auto_pots}]
        check("自动喂养执行：饲料厂队列真的多出这几锅（farm_factory_product +N）",
              len(queue) >= want_pots, f"{len(queue)} 行")
        wheat_after = int((store_rows(ctx, "farm_warehouse_item",
                                     where={"category": 1, "item_id": 201001})
                           or [{"count": 0}])[0].get("count") or 0)
        check("自动喂养执行：原料按响应的 items_cost 实扣（小麦变少）",
              wheat_after < wheat_before, f"{wheat_before} → {wheat_after}")

        # 反过来：仓库里有饲料时 → 只喂、不排产
        ctx.store.update_row("farm_warehouse_item", {"category": 2, "item_id": 203001},
                             {"count": 9}, endpoint="selftest", status="applied",
                             note="自检：给自动喂养备货")
        auto2 = build_preview(ctx, {"id": "animal.auto", "params": {}})
        plan2 = auto2.targets if isinstance(auto2.targets, dict) else {}
        check("自动喂养：仓库有饲料时先喂（不再为它排产）",
              auto2.sendable and bool(plan2.get("feeds"))
              and 203001 not in {p.feed_id for p in plan2.get("produces") or []},
              str([(p.feed_id, p.batches) for p in plan2.get("produces") or []]))
        auto2_done = execute(auto2, ctx, sender=fake_feed, sink=lambda _t: None, delay=0)
        check("自动喂养执行：喂那一段走的是喂养链路（回写成功）",
              auto2_done.ok and auto2_done.reports and auto2_done.reports[0].applied,
              auto2_done.summary())

        # ---- 自动一轮必须**先收动物产物** ----
        # 2026-10-18 的真事故：11 只动物产物到点 17 小时没人收，货仓里鸡蛋/牛奶一直是 0，
        # 订单缺这两样时 `plan_production` 只能报「没有能生产的工厂」，整单永远补不上。
        _toggle_ready(True)
        auto3 = build_preview(ctx, {"id": "animal.auto", "params": {}})
        check("自动一轮：有产物待收时先发 animals/harvest（产物不会自己进仓库）",
              bool(auto3.requests)
              and "animals/harvest" in str(auto3.requests[0].get("request_text") or ""),
              str([(r.get("label") or "")[:18] for r in auto3.requests]))
        check("自动一轮：说明里写清「先收动物产物 / 收了才进仓库」",
              any("先收动物产物" in n and "进仓库" in n for n in auto3.notes),
              str(auto3.notes[:2]))
        # 还原搁置的动物（自检动的是真库：留着会让看板以为它们在产，白等一小时）
        for _keep in _parked:
            ctx.store.update_row("farm_yard_animal", {"animal_id": _keep["animal_id"]},
                                 {k: v for k, v in _keep.items() if k != "animal_id"},
                                 endpoint="selftest", status="applied",
                                 note="自检：还原搁置的动物")

        # ---- 动物收货：预演 → 执行 → 回写（抓包 #21464 的形态）----
        check("操作行：一键区有「收取全部产物」按钮",
              any(b["action"]["id"] == "animal.harvest" for b in rows["animal"][0]["buttons"]),
              str([b["label"] for b in rows["animal"][0]["buttons"]]))
        check("操作行：每座栏都有「收这座栏的产物」按钮",
              bool(rows["animal_rows"])
              and all(any(b["action"]["id"] == "animal.harvest.yard" for b in row["buttons"])
                      for row in rows["animal_rows"]))
        hprev = build_preview(ctx, {"id": "animal.harvest", "params": {}})
        harvest_ids = [int(a.get("animal_id")) for plan in (hprev.targets or [])
                       for a in plan.animals_rows]
        check("收货预演：挑出「有产物待收」的动物并按产物分条请求",
              hprev.sendable and len(hprev.requests) == len(hprev.targets) >= 1
              and seeded_ready[0] in harvest_ids,
              f"{hprev.summary()} ｜ ids={harvest_ids}")
        check("收货预演：yards_info 是**裸 ID 数组**（不是喂养那种 last_interval 对象）",
              '"animals":[' in hprev.requests[0]["body"]
              and "last_interval" not in hprev.requests[0]["body"]
              and '"yard_id":"' in hprev.requests[0]["body"],
              hprev.requests[0]["body"][:160])
        check("收货预演：预期里说明「收完回空闲」与「产物按 items_inc 入仓」",
              any("空闲" in line for line in hprev.expected)
              and any("items_inc" in line for line in hprev.expected),
              str(hprev.expected[:2]))

        egg_before = int((store_rows(ctx, "farm_warehouse_item",
                                    where={"category": 2, "item_id": 202001})
                          or [{"count": 0}])[0].get("count") or 0)

        def fake_animal_harvest(batch, **kwargs):
            ts = batch.ts
            yards = json.loads(batch.params["yards_info"])
            total = sum(len(yard["animals"]) for yard in yards)
            body = {"result": 1, "messages": [
                {"op_time": ts, "yards": [{"id": int(yard["yard_id"]),
                                           "animals": [{"animal_id": aid}
                                                       for aid in yard["animals"]]}
                                          for yard in yards],
                 "msg_type": 8, "adAccelerate": 0},
                {"warehouses": [{"category": 2, "items_inc": [
                    {"item_id": batch.params["item_id"], "count": total}]}],
                 "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
                {"op_time": ts, "exp_inc": 3, "msg_type": 103, "farm_id": "SELFTEST"},
            ]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = OUT_DIR / f"animals-harvest-{ts}-{batch.params['item_id']}.resp.txt"
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        hgot = execute(hprev, ctx, sender=fake_animal_harvest, sink=lambda _t: None, delay=0)
        check("收货执行：回写成功", hgot.ok and hgot.reports[0].applied, hgot.summary())
        ready_row = next(r for r in store_rows(ctx, "farm_yard_animal")
                         if int(r["animal_id"]) == seeded_ready[0])
        check("收货执行：那只动物回到空闲（last_feed_time=-1 / product_status=0）",
              int(ready_row["last_feed_time"]) == -1 and int(ready_row["product_status"]) == 0,
              str(ready_row))
        egg_after = int((store_rows(ctx, "farm_warehouse_item",
                                  where={"category": 2, "item_id": 202001})
                         or [{"count": 0}])[0].get("count") or 0)
        egg_plan = sum(int(p.count) for p in hprev.targets if int(p.product_id) == 202001)
        check("收货执行：产物按 items_inc 入仓（鸡蛋按只数增加）",
              egg_after == egg_before + egg_plan and egg_plan >= 1,
              f"{egg_before} → {egg_after}（计划 {egg_plan} 只）")
        check("收货执行：animal_log 记了 kind=harvest、源 animals-harvest:*",
              any(r["kind"] == "harvest" and str(r["source"]).startswith("animals-harvest:")
                  for r in ctx.store.animal_log(limit=20)),
              str(ctx.store.animal_log(limit=1)))
        check("操作流水合并里有「动物收取」",
              any(row and row[0] == "动物收取" for row in action_log_rows(ctx)),
              str(action_log_rows(ctx)[:1]))
        again_h = build_preview(ctx, {"id": "animal.harvest", "params": {}})
        check("收完之后这批动物不再出现在收货计划里（已回空闲）",
              not any(int(a.get("animal_id")) in harvest_ids
                      for plan in (again_h.targets or []) for a in plan.animals_rows)
              or not again_h.sendable,
              str([int(a.get("animal_id")) for plan in (again_h.targets or [])
                   for a in plan.animals_rows]))

        # ---- 工厂：预演 + 真回写（假 sender，响应结构与抓包 #21019/#21033 同构）----
        factories = factory_rows(ctx)
        sugar = next((f for f in factories if f.item_id == 105005), None)
        if sugar is not None and sugar.building:
            # 自检底稿是一份**旧快照**：那三座厂当时正在建造（`build_status=1`），
            # 现在排产会被服务端拒（20083 建造还未完成），本地也不再往它排。
            # 这段要测的是排产/取消链路，所以先把它按「已建好」造出来。
            ctx.store.update_row("farm_factory", {"id": sugar.id}, {"build_status": 0},
                                 endpoint="selftest", status="applied",
                                 note="自检：把这座厂当成已建好（底稿快照里它在建造）")
            factories = factory_rows(ctx)
            sugar = next((f for f in factories if f.item_id == 105005), None)
        if sugar is not None:
            # 造成「有一锅完工红糖」的状态（真实快照里可能已经收过了）
            if not sugar.ready:
                ctx.store.add_row("farm_factory_product",
                                  {"product_id": 15816360912, "id": sugar.id},
                                  {"factory_id": sugar.id, "factory_item_id": sugar.item_id,
                                   "item_id": 204014, "left_time": -1,
                                   "produce_start_time": 1792138915915,
                                   "doubleCollect": 0, "onBoardIndex": 0, "onBoard": 0,
                                   "time": 1792137717415},
                                  endpoint="selftest", note="自检：造成完工待收")
            fpreview = build_preview(ctx, {"id": "factory.harvest.one",
                                           "params": {"factory_id": str(sugar.id)}})
            check("工厂收获预演：选出完工产品 → 1 条请求",
                  fpreview.sendable and len(fpreview.requests) == 1,
                  f"{fpreview.summary()} ｜ {fpreview.problems[:1]}")
            check("工厂收获预演：请求体与抓包 #21019 同构"
                  "（factory_id/product_ids/rainbow_coin=0/undefined 字面量）",
                  fpreview.requests and all(
                      k in fpreview.requests[0]["body"]
                      for k in ("factory_id=", "product_ids=", "rainbow_coin=0",
                                "rainbow_discount_item=undefined")),
                  fpreview.requests[0]["body"][:160] if fpreview.requests else "")
            check("工厂收获预演：预期效果说明出队/入库/经验",
                  any("出队" in line for line in fpreview.expected)
                  and any("入库" in line for line in fpreview.expected))

            # 货仓放不下 → 本地就拦住：服务端会整批回 20007，自动收也不该硬打
            goods = ctx.store.table_rows("farm_warehouse_item", where={"category": 2})
            room = fa.warehouse_capacity(ctx.store, fa.PRODUCT_CATEGORY)
            if goods and room:
                first = goods[0]
                before = int(first.get("count") or 0)
                ctx.store.update_row("farm_warehouse_item",
                                     {"category": 2, "item_id": first["item_id"]},
                                     {"count": int(room) + 1},
                                     endpoint="selftest", status="applied",
                                     note="自检：把货仓塞满，验收获前的容量守卫")
                blocked = build_preview(ctx, {"id": "factory.harvest", "params": {}})
                check("工厂收获预演：货仓放不下就一条都不发（服务端会整批 20007）",
                      not blocked.sendable
                      and any("货仓放不下" in why for why in blocked.problems),
                      str(blocked.problems[:1]))
                ctx.store.update_row("farm_warehouse_item",
                                     {"category": 2, "item_id": first["item_id"]},
                                     {"count": before},
                                     endpoint="selftest", status="applied",
                                     note="自检：恢复货仓")
                again = build_preview(ctx, {"id": "factory.harvest.one",
                                            "params": {"factory_id": str(sugar.id)}})
                check("工厂收获预演：空间腾出来就立刻恢复可发（不是死锁）",
                      again.sendable, f"{again.summary()} ｜ {again.problems[:1]}")

            def fake_factory(batch, **kwargs):
                ts = batch.ts
                if batch.kind == "harvest":
                    body = {"result": 1, "messages": [
                        {"op_time": ts, "exp_inc": 4, "msg_type": 103, "farm_id": "SELFTEST"},
                        {"warehouses": [{"category": 2, "items_inc": [
                            {"item_id": 204014, "count": 1}]}],
                         "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
                        {"factory_id": batch.factory_id, "temp_capacity_end_times": [],
                         "product_ids": batch.product_ids, "op_time": ts, "msg_type": 10}]}
                    stem = f"factory-harvest-{ts}-{batch.product_ids[0]}"
                elif batch.kind == "produce":
                    body = {"result": 1, "messages": [
                        {"product_item_id": batch.item_id, "produce_status": 0, "op_time": ts,
                         "products": [{"left_time": 1199985, "doubleCollect": 0,
                                       "item_id": batch.item_id, "onBoardIndex": 0,
                                       "product_id": 15816503995, "onBoard": 0,
                                       "time": ts, "produce_start_time": ts}],
                         "factory_id": batch.factory_id, "temp_capacity_end_times": [],
                         "product_id": 0, "board_quantity": 0, "msg_type": 9},
                        {"warehouses": [{"items_cost": [{"item_id": 201004, "count": 1}],
                                         "category": 1}],
                         "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"}]}
                    stem = f"factory-produce-{ts}-{batch.item_id}"
                elif batch.kind == "cancel":
                    body = {"result": 1, "messages": [
                        {"product_item_id": batch.item_id, "produce_status": 0,
                         "op_time": ts, "products": [], "factory_id": batch.factory_id,
                         "temp_capacity_end_times": [], "product_id": 0,
                         "board_quantity": 0, "msg_type": 470},
                        {"warehouses": [{"category": 1, "items_inc": [
                            {"item_id": 201004, "count": 1}]}],
                         "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"}]}
                    stem = f"factory-cancel-{ts}-{batch.product_ids[0]}"
                text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
                out = OUT_DIR / f"{stem}.resp.txt"
                out.write_text(text, encoding="utf-8")
                return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

            goods_before = fl.warehouse_count(ctx.store, 204014, category=2)
            harvested_f = execute(fpreview, ctx, sender=fake_factory, sink=lambda _t: None,
                                  delay=0)
            check("工厂收获执行：回写成功", harvested_f.ok and harvested_f.sent == 1,
                  harvested_f.summary())
            check("工厂收获执行：product 15816360912 已出队",
                  not ctx.store.table_rows("farm_factory_product",
                                           where={"product_id": 15816360912}))
            check("工厂收获执行：仓库 category=2 红糖 +1",
                  fl.warehouse_count(ctx.store, 204014, category=2)
                  == (goods_before or 0) + 1,
                  f"{goods_before} → {fl.warehouse_count(ctx.store, 204014, category=2)}")
            check("工厂收获执行：factory_log 流水入账",
                  len(ctx.store.factory_log(kind="harvest", limit=10)) == 1)

            # 排产：先给仓库补上原料（自检快照里甘蔗数量不确定）
            cane = ctx.store.table_rows("farm_warehouse_item",
                                        where={"category": 1, "item_id": 201004})
            if cane:
                ctx.store.update_row("farm_warehouse_item", {"category": 1, "item_id": 201004},
                                     {"count": 10}, endpoint="selftest", status="applied",
                                     note="自检：补原料")
            else:
                ctx.store.add_row("farm_warehouse_item", {"category": 1, "item_id": 201004},
                                  {"count": 10}, endpoint="selftest", note="自检：补原料")
            ppreview = build_preview(ctx, {"id": "factory.produce",
                                           "params": {"factory_id": str(sugar.id),
                                                      "item_id": "204014"}})
            check("工厂排产预演：前置校验通过 → 1 条请求",
                  ppreview.sendable and len(ppreview.requests) == 1,
                  f"{ppreview.summary()} ｜ {ppreview.problems[:1]}")
            check("工厂排产预演：请求体与抓包 #21033 同构（只有 factory_id + item_id）",
                  ppreview.requests and "factory_id=" in ppreview.requests[0]["body"]
                  and "item_id=204014" in ppreview.requests[0]["body"]
                  and "rainbow" not in ppreview.requests[0]["body"],
                  ppreview.requests[0]["body"][:160] if ppreview.requests else "")
            bad_preview = build_preview(ctx, {"id": "factory.produce",
                                              "params": {"factory_id": str(sugar.id),
                                                         "item_id": "204001"}})
            check("工厂排产预演：排不属于这座工厂的产品 → 拒绝（不可发）",
                  not bad_preview.sendable and any("不是" in p for p in bad_preview.problems),
                  str(bad_preview.problems[:1]))
            produced_f = execute(ppreview, ctx, sender=fake_factory, sink=lambda _t: None)
            check("工厂排产执行：回写成功", produced_f.ok and produced_f.sent == 1,
                  produced_f.summary())
            check("工厂排产执行：product 15816503995 入队（left_time=1199985）",
                  int((ctx.store.table_rows("farm_factory_product",
                                            where={"product_id": 15816503995})
                       or [{"left_time": 0}])[0].get("left_time") or 0) == 1199985)
            check("工厂排产执行：扣原料 甘蔗×1",
                  fl.warehouse_count(ctx.store, 201004, category=1) == 9,
                  str(fl.warehouse_count(ctx.store, 201004, category=1)))
            check("工厂排产执行：factory_log 流水入账（produce，含原料）",
                  any(r.get("kind") == "produce" for r in ctx.store.factory_log(limit=10)))

            # ---- 取消生产（#21060）：把刚排的那锅取消掉 —— 退原料、出队删行 ----
            # 2026-10-31 新版式：一座厂多行同卡，取消按钮在「队列 N ｜ 生产中」那一行
            crows = [row for row in ops_rows(ctx)["factory_rows"]
                     if str(row["card"]["key"]) == str(sugar.id)
                     and "生产中" in str(row["caption"])]
            cancel_btns = [b for b in (crows[0]["buttons"] if crows else [])
                           if b["action"]["id"] == "factory.cancel"]
            check("操作行：在产工厂的卡片里有「取消」按钮（每锅一个，带 product_id）",
                  len(crows) == 1 and len(cancel_btns) == 1
                  and cancel_btns[0]["action"]["params"].get("product_id")
                  == "15816503995",
                  str([(r["key"], [b["label"] for b in r["buttons"]]) for r in crows]))
            cpreview = build_preview(ctx, {"id": "factory.cancel",
                                           "params": {"factory_id": str(sugar.id),
                                                      "product_id": "15816503995",
                                                      "item_id": "204014"}})
            check("工厂取消预演：前置校验通过 → 1 条请求",
                  cpreview.sendable and len(cpreview.requests) == 1,
                  f"{cpreview.problems[:1]}")
            check("工厂取消预演：请求体与抓包 #21060 同构"
                  "（factory_id + product_id + item_id=产品自身）",
                  cpreview.requests
                  and all(k in cpreview.requests[0]["body"]
                          for k in ("factory_id=", "product_id=15816503995",
                                    "item_id=204014", "ts=", "sig=")),
                  cpreview.requests[0]["body"][:160] if cpreview.requests else "")
            check("工厂取消预演：预期效果说明退原料 / 进度作废 / 不发经验",
                  any("退原料" in line for line in cpreview.expected)
                  and any("不发经验" in line for line in cpreview.expected))
            cane_before_cancel = fl.warehouse_count(ctx.store, 201004, category=1)
            cancelled = execute(cpreview, ctx, sender=fake_factory, sink=lambda _t: None)
            check("工厂取消执行：回写成功", cancelled.ok and cancelled.sent == 1,
                  cancelled.summary())
            check("工厂取消执行：product 15816503995 出队（业务行删除）",
                  not ctx.store.table_rows("farm_factory_product",
                                           where={"product_id": 15816503995}))
            check("工厂取消执行：仓库退原料 甘蔗 +1（与排产扣的对称）",
                  fl.warehouse_count(ctx.store, 201004, category=1)
                  == (cane_before_cancel or 0) + 1,
                  f"{cane_before_cancel} → "
                  f"{fl.warehouse_count(ctx.store, 201004, category=1)}")
            check("工厂取消执行：factory_log kind=cancel 流水入账",
                  any(r.get("kind") == "cancel" for r in ctx.store.factory_log(limit=10)))
            crows_after = [row for row in ops_rows(ctx)["factory_rows"]
                           if row["key"] == f"factory-cancel-{sugar.id}"]
            check("工厂取消执行：取消后取消行消失（该厂已无在产）", not crows_after,
                  str([r["key"] for r in crows_after]))

        # ---- 流量表：界面上的操作流水 ----
        log_rows = action_log_rows(ctx)
        expected_logs = (len(ctx.store.harvest_log(limit=50))
                         + len(ctx.store.plant_log(limit=50))
                         + len(ctx.store.factory_log(limit=50))
                         + len(ctx.store.animal_log(limit=50)))
        # ---- 新增：订单自动规则（名单 / 小时数）+ 仓库库存策略 ----
        ctx.store.sync_order_board([{
            "order_id": 900001, "slot": 1, "buyer": 1, "coin": 20, "exp": 5,
            "status": 0, "time_left": -1, "descId": 1,
            "items": [{"item_id": 201001, "count": 1}],
        }], at_ms=int(time.time() * 1000), source="selftest")
        auto_preview = build_preview(ctx, {"id": "order.auto", "params": {}})
        check("订单自动一轮：预演能算出请求，且第一条是「取订单」",
              auto_preview.requests and auto_preview.requests[0]["label"].startswith("取订单"),
              auto_preview.summary() + str(auto_preview.problems[:1]))
        check("订单自动一轮：预演里最多交 DEFAULT_MAX_ORDERS 单（默认 3，逐单发）",
              sum(1 for entry in auto_preview.requests
                  if entry["label"].startswith("提交")) <= ol.DEFAULT_MAX_ORDERS,
              "、".join(entry["label"] for entry in auto_preview.requests))
        check("订单自动一轮：预演不写库（规则与策略都没被动过）",
              sp.rules(ctx.store)["blacklist"] == [], str(sp.rules(ctx.store)))

        add_rule = build_preview(ctx, {"id": "order.blacklist.add", "params": {"item_id": "201001"}})
        check("删单名单：加入预演 → 可执行", add_rule.sendable and not add_rule.problems,
              str(add_rule.problems))
        add_done = execute(add_rule, ctx, sink=lambda _t: None)
        check("删单名单：执行后写进 meta", add_done.ok
              and sp.rules(ctx.store)["blacklist"] == [201001], str(sp.rules(ctx.store)))
        auto_blocked = build_preview(ctx, {"id": "order.auto", "params": {}})
        check("名单命中：自动一轮里出现「删单」而不是提交",
              any("删单" in line for line in auto_blocked.lines)
              and not any(entry["label"].startswith("提交") for entry in auto_blocked.requests),
              " / ".join(auto_blocked.lines[:3]))
        cleanup_preview = build_preview(ctx, {"id": "order.cleanup", "params": {}})
        cleanup_labels = [entry["label"] for entry in cleanup_preview.requests]
        check("只删不交：预演第一条是「取订单」，且一条提交都没有",
              bool(cleanup_labels) and cleanup_labels[0].startswith("取订单")
              and not any(line.startswith("提交") for line in cleanup_labels),
              "、".join(cleanup_labels) or str(cleanup_preview.problems[:1]))
        check("只删不交：其余全是「删除订单」（不补货，所以没有种植/排产条目）",
              bool(cleanup_labels[1:])
              and all(line.startswith("删除订单") for line in cleanup_labels[1:]),
              "、".join(cleanup_labels))
        check("只删不交：targets 标明 cleanup 模式并列出要删的单号",
              cleanup_preview.targets.get("mode") == "cleanup"
              and cleanup_preview.targets.get("deletes") == [900001],
              str(cleanup_preview.targets))
        check("只删不交：预演不写库（名单与策略都没动）",
              sp.rules(ctx.store)["blacklist"] == [201001],
              str(sp.rules(ctx.store)))
        cleanup_btn = [btn for btn in ops_rows(ctx)["order"][0]["buttons"]
                       if (btn.get("action") or {}).get("id") == "order.cleanup"]
        check("只删不交：订单页一键行里有「按规则删单」按钮，命中规则时可点",
              bool(cleanup_btn) and cleanup_btn[0]["enabled"]
              and "不提交" in cleanup_btn[0].get("tip", ""),
              str(cleanup_btn))

        remove_rule = build_preview(ctx, {"id": "order.blacklist.remove",
                                          "params": {"item_id": "201001"}})
        execute(remove_rule, ctx, sink=lambda _t: None)
        check("删单名单：移出后回到空", sp.rules(ctx.store)["blacklist"] == [],
              str(sp.rules(ctx.store)))

        hours_preview = build_preview(ctx, {"id": "order.rule.save", "params": {"hours": "3"}})
        hours_done = execute(hours_preview, ctx, sink=lambda _t: None)
        check("自动删单：小时数保存为 3（夹在 0.5~24）",
              hours_done.ok and abs(sp.rules(ctx.store)["max_hours"] - 3.0) < 1e-9,
              str(sp.rules(ctx.store)))

        # ---- 订单板每日奖励（2026-10-31 用户抓包）：10 / 20 单档，只领「可领取」的 ----
        ol.save_daily(ctx.store, order_count=12,
                      boxes=[ol.Box(box_index=10, get_status=ol.BOX_READY,
                                    item_id=904002, item_count=1),
                             ol.Box(box_index=20, get_status=ol.BOX_LOCKED)])
        box_preview = build_preview(ctx, {"id": "order.box", "params": {}})
        check("每日奖励：已完成 12 单 → 只领 10 档这一条（20 档未达成，不多发）",
              box_preview.sendable and len(box_preview.requests) == 1
              and str(box_preview.requests[0].get("body") or "").startswith("box_index=10&"),
              f"{len(box_preview.requests)} 条 / "
              f"{str((box_preview.requests or [{}])[0].get('body') or '')[:40]}")
        check("每日奖励：预演写清「已完成 12 单 + 两档状态」",
              any("已完成 12 单" in line and "20 单档：未达成" in line
                  for line in box_preview.lines), str(box_preview.lines[:1]))
        box_twenty = build_preview(ctx, {"id": "order.box", "params": {"box_index": "20"}})
        check("每日奖励：指名领 20 档 → 本地拦下（未达成，一条都不发）",
              not box_twenty.sendable and not box_twenty.requests
              and any("20 单档" in problem for problem in box_twenty.problems),
              str(box_twenty.problems))
        box_sent: list[str] = []

        def fake_box(batch, **_kwargs):  # noqa: ANN001 —— 与 send_batch 同签名
            box_sent.append(batch.body)
            return ("REQ", "RESP", 200, json.dumps({"result": 1, "messages": [
                {"warehouses": [{"category": 2,
                                 "items_inc": [{"item_id": 904002, "count": 1}]}],
                 "msg_type": 102},
                {"boxList": [{"boxIndex": 10, "getStatus": 2, "itemId": 904002,
                              "itemCount": 1, "expInc": 3420},
                             {"boxIndex": 20, "getStatus": 0}],
                 "orderCount": 12, "msg_type": 226}]}, ensure_ascii=False),
                    Path("box.req.txt"), Path("box.resp.txt"))

        box_out = execute(box_preview, ctx, sender=fake_box, sink=lambda _t: None)
        check("每日奖励：真发了 1 条 boxreward，body 只有 box_index（不带 order_id）",
              box_out.ok and len(box_sent) == 1
              and box_sent[0].startswith("box_index=10&") and "order_id" not in box_sent[0],
              box_sent[0][:40] if box_sent else box_out.summary())
        check("每日奖励：回执里的到手物品进 lines（msg 102 的 items_inc）",
              any("904002" in line or "火车装箱票" in line for line in box_out.lines),
              str(box_out.lines[:3]))
        daily_after = ol.daily_of(ctx.store)
        check("每日奖励：响应里 10 档 getStatus=2 → 落库变「已领取」",
              [(b.box_index, b.get_status) for b in daily_after["boxes"]] == [(10, 2), (20, 0)],
              str([(b.box_index, b.get_status) for b in daily_after["boxes"]]))
        box_again = build_preview(ctx, {"id": "order.box", "params": {}})
        check("每日奖励：领过之后 10 档变「已领取」→ 再点没有请求（不重复领）",
              not box_again.sendable and not box_again.requests,
              str(box_again.problems))
        order_bulk = next(row for row in ops_rows(ctx)["order"] if row["key"] == "bulk-order-run")
        check("每日奖励：订单操作行 hint 显示「已完成 N 单 + 两档状态」",
              "已完成 12 单" in order_bulk["hint"] and "20 单档" in order_bulk["hint"],
              order_bulk["hint"][-70:])
        box_btn = [btn for btn in order_bulk["buttons"]
                   if (btn.get("action") or {}).get("id") == "order.box"]
        check("每日奖励：订单一键行里有「领每日奖励」按钮（都领完就置灰）",
              bool(box_btn) and not box_btn[0]["enabled"]
              and "每日奖励" in box_btn[0]["label"], str(box_btn))
        # 复位成「两档都可领」，免得影响后面的用例
        ol.save_daily(ctx.store, order_count=20,
                      boxes=[ol.Box(box_index=10, get_status=ol.BOX_READY),
                             ol.Box(box_index=20, get_status=ol.BOX_READY)])
        both = build_preview(ctx, {"id": "order.box", "params": {}})
        check("每日奖励：两档都可领 → 正好两条请求（10 在前、20 在后）",
              [str(entry.get("body") or "")[:12] for entry in both.requests]
              == ["box_index=10", "box_index=20"],
              str([str(entry.get("body") or "")[:12] for entry in both.requests]))
        ol.save_daily(ctx.store, order_count=None, boxes=[])

        # ---- 删单配额与优先次序（2026-10-19：名单命中的单不能被每轮上限饿死）----
        named_hits = [(None, {"reasons": ["名单：猪肉"]}) for _ in range(4)]
        zero_hits = [(None, {"reasons": ["零库存且不自动生产：鸡蛋"]}) for _ in range(3)]
        check("删单配额：名单命中 4 单 → 至少放 4 单（不被每轮 2 单截断）",
              _delete_quota(named_hits, 2) == 4, str(_delete_quota(named_hits, 2)))
        check("删单配额：最多 7 个槽位（不会无限发）",
              _delete_quota(named_hits * 3, 2) == sp.MAX_DELETE_HARD_CAP,
              str(_delete_quota(named_hits * 3, 2)))
        check("删单配额：没有名单命中时按常规上限（6）",
              _delete_quota(zero_hits, sp.MAX_DELETE_PER_ROUND) == sp.MAX_DELETE_PER_ROUND,
              str(_delete_quota(zero_hits, sp.MAX_DELETE_PER_ROUND)))
        check("删单排序：名单 > 零库存 > 超时",
              _delete_rank({"reasons": ["名单：猪肉"]})
              < _delete_rank({"reasons": ["零库存且不自动生产：鸡蛋"]})
              < _delete_rank({"reasons": ["预计 4.0 小时 > 上限 2 小时"]}))

        seed_preview = build_preview(ctx, {"id": "warehouse.seed", "params": {}})
        seed_done = execute(seed_preview, ctx, sink=lambda _t: None)
        check("仓库策略：铺默认清单后两个仓库都有物品行",
              seed_done.ok and len(sp.policies(ctx.store)) >= 5,
              str(len(sp.policies(ctx.store))))

        policy_preview = build_preview(ctx, {
            "id": "warehouse.policy.save",
            "params": {"item_id": "201001", "min_count": "5", "max_count": "20",
                       "auto_produce": "1", "auto_sell": "1"}})
        policy_done = execute(policy_preview, ctx, sink=lambda _t: None)
        saved = sp.policy_of(ctx.store, 201001)
        check("仓库策略：单件保存（下限/上限/两个开关）",
              policy_done.ok and (saved.min_count, saved.max_count,
                                  saved.auto_produce, saved.auto_sell) == (5, 20, True, True),
              saved.describe())
        bad = build_preview(ctx, {"id": "warehouse.policy.save",
                                 "params": {"item_id": "201001", "min_count": "30",
                                            "max_count": "10"}})
        check("仓库策略：下限大于上限被拦住（不可发）",
              not bad.sendable and any("不能大于" in p for p in bad.problems),
              str(bad.problems[:1]))

        # 自动出售：把上限压到 1（下限同时归零）→ 库存必然高于上限 → 预演里有一条 market/sale
        execute(build_preview(ctx, {"id": "warehouse.policy.save",
                                    "params": {"item_id": "201001", "min_count": "0",
                                               "max_count": "1"}}),
                ctx, sink=lambda _t: None)
        check("自动出售：前置库存够测（小麦 ≥2）",
              sp.stock(ctx.store).get(201001, 0) >= 2, str(sp.stock(ctx.store).get(201001)))
        sell_preview = build_preview(ctx, {"id": "warehouse.sell", "params": {}})
        check("自动出售：高于上限才有请求，且一条只带一种物品 + 数量",
              sell_preview.sendable
              and all("item_id=201001" in entry["body"] and "count=" in entry["body"]
                      for entry in sell_preview.requests),
              " / ".join(entry["label"] for entry in sell_preview.requests[:2])
              + str(sell_preview.problems[:1]))

        restock_preview = build_preview(ctx, {"id": "warehouse.restock", "params": {}})
        check("仓库补货：预演不崩，且给出「补什么 / 为什么没有」",
              bool(restock_preview.requests or restock_preview.problems),
              restock_preview.summary())

        # ---- 移出监控：不能生产的物品不必占着清单 ----
        drop_preview = build_preview(ctx, {"id": "warehouse.policy.drop",
                                           "params": {"item_id": "201001"}})
        check("移出监控：是纯本地写（不发包、不弹确认）",
              drop_preview.local and not drop_preview.requests
              and drop_preview.targets.get("mode") == "drop",
              str(drop_preview.targets))
        drop_done = execute(drop_preview, ctx, sink=lambda _t: None)
        check("移出监控：执行后策略行没了、并记进隐藏名单",
              drop_done.ok and not sp.policy_of(ctx.store, 201001).configured
              and 201001 in sp.hidden_items(ctx.store),
              sp.policy_of(ctx.store, 201001).describe())
        _bulk, rows_after = warehouse_rows(ctx)
        check("移出监控：有库存也不再自动回到逐物品清单",
              all("201001" not in str(row.get("caption")) for row in rows_after),
              str([row.get("caption") for row in rows_after][:3]))
        add_row = next((row for row in rows_after if row.get("key") == "policy-add"), None)
        add_ids = [opt["value"] for opt in
                   ((add_row or {}).get("inputs") or [{}])[0].get("options") or []]
        check("移出监控：落到块首「加回监控」下拉里（能加回来）",
              add_row is not None and "201001" in add_ids
              and add_ids[0] == "201001",
              f"{len(add_ids)} 件候选，前三 {add_ids[:3]}")
        check("移出后下拉行明确写「已移出监控」（不是静默消失）",
              "已移出监控" in str((add_row or {}).get("caption"))
              and (add_row or {}).get("tone") == "ok",
              str((add_row or {}).get("caption")))

        # ---- 「数量为 0 且未解锁」的物品：**清单里本来就有它**（2026-10-19 改口径）----
        # 以前要先去「加入监控物品」下拉里把它加进来才有一行可改；现在清单一开局就是
        # 两仓全集，所以这里断言的是「它在清单里、并且行上标了未解锁」。
        lv_now = ctx.level
        stock_map = sp.stock(ctx.store)
        locked_zero = next((i for cat in (1, 2)
                            for i in sp.catalog_items(cat, max_level=None)
                            if (sp.unlock_level(i) or 0) > (lv_now or 0)
                            and stock_map.get(i, 0) == 0), None)
        locked_row = next((row for row in rows_after
                           if row.get("key") == f"policy-{locked_zero}"), None)
        check("0 库存 + 未解锁 的道具**直接在逐物品清单里**（不用先「加入监控」）",
              locked_zero is not None and locked_row is not None,
              f"{locked_zero} ｜ 清单 {len(rows_after)} 行")
        check("未解锁的清单行 hint 带「※未解锁(LvN)」",
              "※未解锁(Lv" in str((locked_row or {}).get("hint")),
              str((locked_row or {}).get("hint")))
        # 清单里到底是不是「全集」：两仓配置表 − 已移出，每一件都得有一行
        # 鱼饵 / 海鲜这 6 件按用户要求搬到「鱼饵垂钓」页，不算「漏项」——
        # 谷仓清单里本来就不该有它们（`store_policy.FISHERY_ITEM_IDS`）。
        expect_all = ((set(sp.catalog_items(1)) | set(sp.catalog_items(2)))
                      - sp.hidden_items(ctx.store) - sp.FISHERY_ITEM_IDS)
        got_rows = {int(str(row["key"]).split("-", 1)[1]) for row in rows_after
                    if str(row.get("key", "")).startswith("policy-")
                    and row.get("key") != "policy-add"}
        check("清单默认就是两仓全集（减去已移出的、减去搬到垂钓页的 6 件）：不截断、不漏项",
              expect_all <= got_rows,
              f"{len(got_rows)} 行 vs 应有 {len(expect_all)} 栏（缺 "
              f"{len(expect_all - got_rows)} 件）")
        # ---- 行序：2026-10-31 用户口径「货仓 逐项库存监控 · 工厂产品（货仓）+
        # 其它（125 行）这部分的产品按照工厂来源排序，现在太乱了」----
        # 行序键取**配置表里的工厂建筑 id**（`sp.maker_building`）：同厂产物连在一起，
        # 厂与厂按 105003 → 105032 升序。这里钉住「货仓段非递减」和「谷仓段没被改坏」。
        def _ids_in(group_key: str) -> list[int]:
            return [int(str(row["key"]).split("-", 1)[1]) for row in rows_after
                    if str(row.get("key", "")).startswith("policy-")
                    and row.get("key") != "policy-add"
                    and sp.monitor_group(int(str(row["key"]).split("-", 1)[1])) == group_key]

        _factory_ids = _ids_in("factory")
        _factory_bids = [sp.maker_building(i)[0] for i in _factory_ids]
        check("货仓段按工厂来源排序：同厂产物的行连在一起、厂与厂按建筑 id 升序",
              bool(_factory_bids) and _factory_bids == sorted(_factory_bids),
              f"{len(_factory_ids)} 行 ｜ {len(set(_factory_bids))} 座厂 ｜ "
              f"首 {_factory_bids[:3]} 尾 {_factory_bids[-3:]}")
        check("同一座厂的产物按「解锁等级 → 道具 ID」升序（厂内不打乱）",
              all([i for i, b in zip(_factory_ids, _factory_bids) if b == one]
                  == sorted([i for i, b in zip(_factory_ids, _factory_bids) if b == one],
                            key=lambda i: (sp.unlock_level(i) or 0, i))
                  for one in set(_factory_bids)),
              str(_factory_ids[:6]))
        _crop_ids = _ids_in("crops")
        check("谷仓段行序没被改坏（仍是 解锁等级 → 道具 ID；非工厂品建筑 id 为 0）",
              _crop_ids == sorted(_crop_ids,
                                  key=lambda i: (sp.unlock_level(i) or 0, i)),
              str(_crop_ids[:6]))
        check("行序键只吃配置表（与库存 / 开关无关）：同一件东西两次算出来一样",
              _monitor_sort_key(204001) == _monitor_sort_key(204001)
              == (105003, sp.unlock_level(204001) or 0, 204001),
              str(_monitor_sort_key(204001)))
        add_ids_now = [opt["value"] for opt in
                       ((add_row or {}).get("inputs") or [{}])[0].get("options") or []]
        check("「加回监控」下拉里**只剩被移出的**（清单已是全集，没有「没进清单」这回事）",
              set(int(x) for x in add_ids_now) == sp.hidden_items(ctx.store),
              f"{len(add_ids_now)} 件 vs 已移出 {len(sp.hidden_items(ctx.store))} 件")
        # 0 库存 + 未解锁 → 加进目录（本地写，不发包），加完成为 0~0 的监控行
        add_locked = build_preview(ctx, {"id": "warehouse.policy.save",
                                         "params": {"item_id": str(locked_zero)}})
        add_locked_done = execute(add_locked, ctx, sink=lambda _t: None)
        check("未解锁道具能加进目录（0~0 本地策略行，不发包）",
              locked_zero is not None and add_locked.local
              and add_locked_done.ok
              and sp.policy_of(ctx.store, locked_zero).configured,
              add_locked.summary())
        _b3, rows_locked = warehouse_rows(ctx)
        check("加进去之后它作为逐物品行出现（在目录里，不在下拉里）",
              any(sp.label_of(locked_zero) in str(row.get("caption"))
                  for row in rows_locked)
              and all(str(locked_zero) not in str(opt)
                      for row in rows_locked if row.get("key") == "policy-add"
                      for opt in ((row.get("inputs") or [{}])[0].get("options") or [])),
              str([row.get("key") for row in rows_locked][-3:]))
        # 收尾：把这件撤掉，后面「加回来」的断言按原样跑
        execute(build_preview(ctx, {"id": "warehouse.policy.drop",
                                    "params": {"item_id": str(locked_zero)}}),
                ctx, sink=lambda _t: None)
        sp.unhide_item(ctx.store, locked_zero)
        again = build_preview(ctx, {"id": "warehouse.policy.drop",
                                    "params": {"item_id": "201001"}})
        check("重复移出不再报错（幂等：没有策略行也照样记入隐藏名单）",
              again.sendable and not again.problems and again.targets.get("had_policy") is False,
              str(again.problems[:1]) or str(again.targets))
        rejoin = build_preview(ctx, {"id": "warehouse.policy.save",
                                     "params": {"item_id": "201001"}})
        execute(rejoin, ctx, sink=lambda _t: None)
        _bulk2, rows_back = warehouse_rows(ctx)
        check("从下拉加回来后：策略行重建、隐藏名单清掉、清单重新显示",
              sp.policy_of(ctx.store, 201001).configured
              and 201001 not in sp.hidden_items(ctx.store)
              and any(sp.label_of(201001) in str(row.get("caption"))
                      for row in rows_back),
              str(sp.hidden_items(ctx.store)))
        # ---- 逐物品行必须标「来源」：养殖 / 种植 / 工厂（2026-10-18 用户反馈）----
        _policy_rows = [row for row in rows_after
                        if str(row.get("key", "")).startswith("policy-")
                        and row.get("key") != "policy-add"]
        check("逐物品行都标了来源（种植 / 养殖 / 工厂 / 果园 / 来源未知）",
              bool(_policy_rows) and all(
                  any(tag in str(row.get("caption"))
                      for tag in (" · 种植", " · 养殖", " · 工厂", " · 果园",
                                  " · 来源未知"))
                  for row in _policy_rows),
              str([row.get("caption") for row in _policy_rows[:3]]))
        # 2026-10-31 用户指出：苹果 205001 … 芒果 205008 是果树产物，被报成了
        # 「种植 ｜ 自己种地，成熟后农田通道收」。它们进谷仓（category=1），
        # 但产地是果园花圃（fruit/harvest），来源必须是「果园」。
        fruit_rows = [row for row in _policy_rows
                      if any(f"（{iid}）" in str(row.get("caption"))
                             for iid in (205001, 205002, 205003, 205004,
                                         205005, 205006, 205007, 205008))]
        check("果树产物（苹果 205001 …）标「果园」并指向果园花圃，不是「种植 / 农田通道」",
              bool(fruit_rows) and all(
                  " · 果园（" in str(row.get("caption"))
                  and "果园花圃收" in str(row.get("hint"))
                  and "农田通道" not in str(row.get("hint"))
                  for row in fruit_rows),
              str([(row.get("caption"), row.get("hint")) for row in fruit_rows[:2]]))
        egg_row = next((row for row in _policy_rows if "202001" in str(row.get("caption"))),
                       None)
        check("养殖产物行写「养殖（母鸡产出）」+「等母鸡产出，养殖通道收」",
              egg_row is not None
              and " · 养殖（母鸡产出）" in str(egg_row.get("caption"))
              and "养殖通道收" in str(egg_row.get("hint")),
              str((egg_row or {}).get("caption")) + " ｜ " + str((egg_row or {}).get("hint")))
        check("养殖产物行的「生产」开关不背锅（tip 说明归养殖通道收货）",
              egg_row is not None and all(
                  "不负责" in str(opt.get("tip"))
                  for opt in egg_row.get("inputs") or [] if opt.get("id") == "auto_produce"),
              str([opt.get("tip") for opt in (egg_row or {}).get("inputs") or []
                   if opt.get("id") == "auto_produce"]))
        check("逐物品行改成「改完自动保存」+「移出监控」按钮",
              all(row.get("autosave_action", {}).get("action", {}).get("id")
                  == "warehouse.policy.save"
                  for row in rows_after if str(row.get("key", "")).startswith("policy-")
                  and row.get("key") != "policy-add")
              and any(b["action"]["id"] == "warehouse.policy.drop"
                      for row in rows_after for b in row.get("buttons") or [])
              and not any(b["label"] == "保存" for row in rows_after
                          for b in row.get("buttons") or []),
              str(rows_after[0].get("buttons")))

        # 操作流水把收获/种植/工厂/动物合并展示
        check("操作流水把收获/种植/工厂/动物合并展示",
              len(log_rows) == min(20, expected_logs), f"{len(log_rows)} vs {expected_logs}")
        check("操作流水带 source（可对回落盘报文）",
              all(any(prefix in row[5] for prefix in ("crops-", "factory-", "animals-"))
                  for row in log_rows),
              str(log_rows[:1]))

        # ---- 看板侧：操作台页真的把按钮画出来了 ----
        pages = viewer_mod.build_pages(base_doc, catalog.get_catalog(), meta, ctx=ctx)
        page_ids = [p["id"] for p in pages]
        check("看板：不再有独立「操作台」页（操作已并入各板块）",
              "ops" not in page_ids, str(page_ids))
        for pid, action_prefix in (("fields", ("harvest.", "plant.")),
                                   ("factories", ("factory.",)),
                                   # 养殖页：动物动作 + **饲料厂动作**（2026-10-19 搬过来的）
                                   ("yards", ("animal.", "factory."))):
            item = next((p for p in pages if p["id"] == pid), None)
            check(f"看板：{pid} 页存在", item is not None, str(page_ids))
            if item is None:
                continue
            # 「逐项库存监控」那一段（2026-10-29）里面是 `warehouse.policy.*` 的物品策略行，
            # 不是本页的操作动作 —— 这里只看页面自己的操作区。
            action_blocks = [b for b in item["blocks"] if b["kind"] == "actions"
                             and "逐项库存监控" not in str(b.get("title") or "")]
            check(f"看板：{pid} 页自带操作区块", bool(action_blocks),
                  str([b["kind"] for b in item["blocks"]]))
            buttons = [b for block in action_blocks for row in block.get("rows") or []
                       for b in row.get("buttons") or []]
            check(f"看板：{pid} 页的按钮来自操作层注册表",
                  bool(buttons) and all(b["action"]["id"] in ACTIONS_BY_ID for b in buttons),
                  str([b["action"]["id"] for b in buttons][:6]))
            check(f"看板：{pid} 页的按钮是本板块的动作（{action_prefix[0]}*）",
                  all(str(b["action"]["id"]).startswith(action_prefix) for b in buttons),
                  str(sorted({b["action"]["id"] for b in buttons})))
            check(f"看板：{pid} 页的按钮动作能被操作层受理",
                  all(build_preview(ctx, b["action"]) is not None for b in buttons))
        fields_item = next(p for p in pages if p["id"] == "fields")
        check("看板：农田页把「一键」放在最上面（打开就能干活）",
              fields_item["blocks"][0]["kind"] == "actions"
              and "一键" in str(fields_item["blocks"][0].get("title") or ""),
              str([b.get("title") or b["kind"] for b in fields_item["blocks"][:3]]))
        check("看板：纯文件模式（ctx=None）只读 —— 不摆任何操作按钮",
              all(b["kind"] != "actions"
                  for item in viewer_mod.build_pages(base_doc, catalog.get_catalog(), meta)
                  for b in item["blocks"]))

        # ---- 每日想你（小程序链路）：注册 / 预演 / 「一天只打一次」----
        check("看板：有「每日想你」页（打卡 / 纪念日 / 爱情树）",
              "checkin" in page_ids, str(page_ids))
        checkin_item = next((p for p in pages if p["id"] == "checkin"), None)
        check("看板：打卡页自带操作区块",
              bool(checkin_item) and any(b["kind"] == "actions"
                                         for b in checkin_item["blocks"]))
        for action_id in ("checkin.daily", "checkin.refresh", "checkin.tree"):
            check(f"打卡动作三件套都注册了：{action_id}",
                  action_id in ACTIONS_BY_ID and action_id in _PREPARERS
                  and action_id in _RUNNERS)
        check("打卡是写操作、刷新是只读（界面据此决定要不要弹确认）",
              ACTIONS_BY_ID["checkin.daily"]["write"] is True
              and ACTIONS_BY_ID["checkin.refresh"]["write"] is False)

        real_state_path, real_transport = (checkin_mod.STATE_PATH_OVERRIDE,
                                           checkin_mod.TRANSPORT)
        real_token = ctx.token
        state_file = Path(tmp) / "checkin_state.json"
        today_text = time.strftime("%Y-%m-%d")
        try:
            checkin_mod.STATE_PATH_OVERRIDE = state_file
            checkin_mod.save_state({
                "user": {"me": "我", "lover": "她", "days_together": 284},
                "punch": {"today": today_text, "punched": True, "at": today_text + " 08:00:00",
                          "status": "success", "message": "想念宝宝成功"},
                "month": {"elapsed": 19, "punched": 3, "streak": 2, "rate": 15.8,
                          "missed": [], "days": [], "raw": {}},
                "updated_at": today_text + " 08:00:00",
            })
            blocked = build_preview(ctx, {"id": "checkin.daily", "params": {}})
            check("今天已经打过卡 → 预演不可发、一条请求都不排",
                  not blocked.sendable and not blocked.requests, str(blocked.problems))
            punch_row = checkin_rows(ctx)[0]
            check("看板：已打卡时「今天想你」按钮置灰",
                  punch_row["buttons"][0]["action"]["id"] == "checkin.daily"
                  and punch_row["buttons"][0]["enabled"] is False,
                  str(punch_row["buttons"][0]))

            # 广告次数口径回归：⟳ 取数同步的 lefts_now=4，但上次领完 lefts_after=0
            # —— 操作行必须和卡片 / 总览一样报 4 次（以前读 lefts_after，「两类都是 0 次」）
            checkin_mod.save_state({
                "punch": {"today": today_text, "punched": True},
                "farm_ad": {"claimed": 4,
                            "lefts_before": {"ad_video_left_count": 4},
                            "lefts_after": {"ad_video_left_count": 0,
                                            "ad_obtain_accelerate_energy_count": 0},
                            "lefts_now": {"ad_video_left_count": 4,
                                          "ad_obtain_accelerate_energy_count": 10},
                            "lefts_at": today_text + " 10:29:10",
                            "checked_at": today_text + " 09:00:00"},
            })
            ad_row = next(row for row in checkin_rows(ctx) if row["key"] == "farm-ad")
            check("广告操作行与卡片/总览同口径（读 lefts_now，不读 lefts_after）",
                  "随机奖励 4 次" in ad_row["hint"] and "体力 10 次" in ad_row["hint"]
                  and ad_row["buttons"][0]["label"] == "领广告奖励", ad_row["hint"])

            checkin_mod.save_state({"punch": {"today": "2000-01-01", "punched": True}})
            fresh = build_preview(ctx, {"id": "checkin.daily", "params": {}})
            check("今天还没打卡 → 预演可发（5 条计划请求）",
                  fresh.sendable and len(fresh.requests) == 5, str(len(fresh.requests)))
            check("打卡预演写明「小程序链路无 sig」（不会误当成农场签名）",
                  "无 sig" in fresh.request_text(), fresh.request_text()[:60])
            refresh_preview = build_preview(ctx, {"id": "checkin.refresh", "params": {}})
            check("刷新预演 5 条只读请求、不含打卡接口",
                  len(refresh_preview.requests) == 5
                  and not any("daily/miss\n" in entry["request_text"]
                              for entry in refresh_preview.requests),
                  str(refresh_preview.problems))

            # 真跑一轮（假传输）：验证「执行 → 落盘 → 当天不再发」这条闭环
            calls = []

            def fake_checkin(base, path, data, *, method="POST", timeout=15, headers=None):
                calls.append(path)
                if "/my/info" in path:
                    return {"result": 1, "user": {"nick_name": "我"},
                            "lover": {"nick_name": "她"},
                            "anni": {"year": 2026, "month": 1, "day": 8, "days_count": 284}}
                if path.endswith("/daily/miss"):
                    return {"result": 1}
                if path.endswith("/daily/miss/record"):
                    return {"result": 1, "rows": [{"date": today_text[:7],
                                                   "punchData": "1" * 19, "validDays": 19}]}
                if path.endswith("/anni/list"):
                    return {"result": 1, "annis": []}
                return {"result": 1}

            checkin_mod.TRANSPORT = fake_checkin
            ctx.token = "selftest-token"
            outcome = execute(fresh, ctx)
            check("打卡执行：有发包、有结果行、无错误",
                  outcome.ok and outcome.sent >= 3 and not outcome.errors,
                  outcome.summary())
            check("打卡执行：真的发了 daily/miss 一次",
                  sum(1 for path in calls if path.endswith("/daily/miss")) == 1, str(calls))
            check("打卡执行：状态落盘（今天=已想你）",
                  checkin_mod.today_punched(checkin_mod.load_state()), str(calls))
            again = build_preview(ctx, {"id": "checkin.daily", "params": {}})
            check("打完当天再点 → 预演不可发（连点也不会重复打）",
                  not again.sendable and not again.requests, str(again.problems))

            tree_preview = build_preview(ctx, {"id": "checkin.tree", "params": {}})
            check("爱情树预演列了 6 类请求、且提示「每件事单独成败」",
                  len(tree_preview.requests) == 6
                  and any("单独成败" in line for line in tree_preview.expected),
                  str(len(tree_preview.requests)))

            # ---- 农场签到（sig 链路）：预演真算签名、执行落同一份状态文件 ----
            signin_preview = build_preview(ctx, {"id": "farm.signin", "params": {}})
            request = (signin_preview.requests or [{}])[0]
            sig = str(request.get("body") or "").rsplit("sig=", 1)[-1]
            check("农场签到预演：1 条请求、body 带 32 位 hex 签名",
                  len(signin_preview.requests) == 1 and len(sig) == 32,
                  f"{len(signin_preview.requests)} / {sig[:16]}")
            check("农场签到预演：明文 d 是农场那套（POST&path&…），不是小程序的空签名",
                  "POST&/v1/game/farm/signin&" in str(request.get("signing") or ""),
                  str(request.get("signing"))[:70])
            check("农场签到预演：token 打码（不把凭证画到界面上）",
                  "selftest-token" not in str(request.get("request_text") or "")
                  and "selftest-token" not in str(request.get("signing") or ""),
                  str(request.get("request_text"))[:60])

            fsig_calls: list[str] = []

            def fake_signin(endpoint: str, body: str, *, timeout: float = 15,
                            use_proxy: bool = False):
                fsig_calls.append(endpoint)
                return 200, fsig.CAPTURE_RESPONSE

            real_signin_transport = fsig.TRANSPORT
            fsig.TRANSPORT = fake_signin
            try:
                signin_outcome = execute(signin_preview, ctx)
            finally:
                fsig.TRANSPORT = real_signin_transport
            check("农场签到执行：只发 1 条、落盘 farm_signin 段",
                  signin_outcome.ok and signin_outcome.sent == 1 and not signin_outcome.errors
                  and len(fsig_calls) == 1
                  and bool(checkin_mod.load_state().get("farm_signin")),
                  signin_outcome.summary())
            check("农场签到落盘：与打卡数据共存（没把 punch 段写没）",
                  bool(checkin_mod.load_state().get("punch")), str(list(checkin_mod.load_state())))
            after_signin = build_preview(ctx, {"id": "farm.signin", "params": {}})
            # ⚠ 抓包回执里的 `today` 是 2026-10-19（写死的），所以这里能验的只有「仍可发」；
            #   「今天已签」那一支按日期走，跨天跑自检就会落到另一支 —— 用纯函数单独钉死。
            check("签完再点：仍可发（重读记录），且说明里讲清重复发不会多给奖励",
                  after_signin.sendable
                  and any(("已经签过" in note) or ("按「天」记一次" in note)
                          for note in after_signin.notes),
                  str(after_signin.notes))
            _today = time.strftime("%Y-%m-%d")
            _yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
            check("已签判定按「服务端 today == 本地今天」：昨天签的不算今天",
                  fsig.signed_today({"signed": True, "today": _today})
                  and not fsig.signed_today({"signed": True, "today": _yesterday})
                  and not fsig.signed_today({"signed": False, "today": _today}))

            # ---- 农场宝箱（判据 gift_box；只开免费，绝不花彩虹币）----
            box_preview = build_preview(ctx, {"id": "farm.giftbox", "params": {}})
            check("宝箱预演：只列 1 条真实请求（panorama 只读；开箱条数要看实时结果，不编造）",
                  len(box_preview.requests) == 1 and box_preview.sendable,
                  f"{len(box_preview.requests)} / sendable={box_preview.sendable}")
            box_request = (box_preview.requests or [{}])[0]
            check("宝箱预演：明文 d 指向 panorama，且 token 打码",
                  "POST&/v1/game/farm/panorama&" in str(box_request.get("signing") or "")
                  and "selftest-token" not in str(box_request.get("request_text") or "")
                  and "selftest-token" not in str(box_request.get("signing") or ""),
                  str(box_request.get("signing"))[:70])
            check("宝箱预演：notes 写明判据是 panorama 的 msg_type=2.gift_box",
                  any("gift_box" in line for line in box_preview.notes),
                  str(box_preview.notes)[:80])
            check("宝箱预演：写明「cost>0 → 立刻停，绝不花彩虹币」",
                  any("绝不花彩虹币" in line for line in box_preview.notes),
                  str(box_preview.notes)[-80:])

            box_calls: list[tuple[str, str]] = []
            box_seq = [
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":1,"cost_rainbow_coin":0}}]}'),
                (200, fgb.CAPTURE_OPEN_RESPONSE),
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":2,"cost_rainbow_coin":0}}]}'),
                (200, '{"result":1,"messages":[{"msg_type":103,"exp_inc":44},'
                      '{"msg_type":101,"exp":44}]}'),
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":3,"cost_rainbow_coin":3}}]}'),
            ]

            def fake_box(endpoint: str, body: str, *, timeout: float = 15,
                         use_proxy: bool = False):
                box_calls.append((endpoint, body))
                return box_seq[len(box_calls) - 1]

            real_box_transport = fgb.TRANSPORT
            fgb.TRANSPORT = fake_box
            try:
                box_outcome = execute(box_preview, ctx)
            finally:
                fgb.TRANSPORT = real_box_transport
            write_calls = [body for endpoint, body in box_calls if endpoint == fgb.PATH_OPEN]
            check("宝箱执行：开了 2 个免费箱，遇到要 3 币的就停",
                  box_outcome.ok and len(write_calls) == 2
                  and any("3 个彩虹币" in line for line in box_outcome.lines),
                  box_outcome.summary())
            check("宝箱执行：**写请求全是 rainbow_coin=0**（绝不花彩虹币）",
                  bool(write_calls) and all("rainbow_coin=0" in body for body in write_calls),
                  str([body.split('&')[0] for body in write_calls]))
            check("宝箱落盘：farm_giftbox 段与打卡/签到数据共存",
                  checkin_mod.load_state().get("farm_giftbox", {}).get("opened") == 2
                  and bool(checkin_mod.load_state().get("farm_signin"))
                  and bool(checkin_mod.load_state().get("punch")),
                  str(sorted(checkin_mod.load_state())))

            # ---- 农场广告奖励（判据 ad_leftcounts；服务端不校验 play_id）----
            ad_preview = build_preview(ctx, {"id": "farm.ad", "params": {}})
            check("广告奖励预演：只列 1 条真实请求（panorama 只读；领几次要看实时次数）",
                  len(ad_preview.requests) == 1 and ad_preview.sendable,
                  f"{len(ad_preview.requests)} / sendable={ad_preview.sendable}")
            ad_request = (ad_preview.requests or [{}])[0]
            check("广告奖励预演：明文 d 指向 panorama，且 token 打码",
                  "POST&/v1/game/farm/panorama&" in str(ad_request.get("signing") or "")
                  and "selftest-token" not in str(ad_request.get("request_text") or "")
                  and "selftest-token" not in str(ad_request.get("signing") or ""),
                  str(ad_request.get("signing"))[:70])
            check("广告奖励预演：notes 写明判据是 msg_type=172.ad_leftcounts",
                  any("ad_leftcounts" in line for line in ad_preview.notes),
                  str(ad_preview.notes)[:80])
            check("广告奖励预演：**明说服务端不校验 play_id**（这是「跳过广告」而非「自动播广告」）",
                  any("不校验 play_id" in line for line in ad_preview.notes),
                  str(ad_preview.notes)[-90:])
            check("广告奖励预演：说明其余五类要选目标、本动作不碰",
                  any("本动作不碰" in line for line in ad_preview.notes),
                  str(ad_preview.notes)[-60:])

            ad_calls: list[tuple[str, str]] = []

            def fake_ad(endpoint: str, body: str, *, timeout: float = 15,
                        use_proxy: bool = False):
                ad_calls.append((endpoint, body))
                if endpoint == far.PATH_PANORAMA:
                    return 200, json.dumps({"result": 1, "messages": [
                        {"msg_type": 2, "level": 14},
                        {"msg_type": 172, "ad_leftcounts": {
                            "ad_video_left_count": 2,
                            "ad_obtain_accelerate_energy_count": 2,
                            "crops_ad_accelerate_left_count": 10}}]})
                if endpoint == far.PATH_VIEW:
                    return 200, far.CAPTURE_FAKE_RESPONSE
                return 200, far.CAPTURE_ENERGY_RESPONSE

            real_ad_transport = far.TRANSPORT
            far.TRANSPORT = fake_ad
            try:
                ad_outcome = execute(ad_preview, ctx)
            finally:
                far.TRANSPORT = real_ad_transport
            ad_view_calls = [body for path, body in ad_calls if path == far.PATH_VIEW]
            ad_energy_calls = [body for path, body in ad_calls if path == far.PATH_ENERGY]
            check("广告执行：随机奖励 2 次 + 体力 2 次，共发 4 条",
                  ad_outcome.ok and len(ad_view_calls) == 2 and len(ad_energy_calls) == 2,
                  f"{len(ad_view_calls)} / {len(ad_energy_calls)}")
            check("广告执行：先随机奖励、后体力（顺序与服务端次数口径一致）",
                  [path for path, _b in ad_calls][-4:]
                  == [far.PATH_VIEW, far.PATH_VIEW, far.PATH_ENERGY, far.PATH_ENERGY],
                  str([path for path, _b in ad_calls]))
            check("广告执行：体力 +120 按响应累计（不是按次数估）",
                  any("+120 体力" in line for line in ad_outcome.lines),
                  str(ad_outcome.lines))
            check("广告执行：每条请求都带 play_id、签名 32 位 hex",
                  all("play_id=" in body and len(body.rsplit("sig=", 1)[-1]) == 32
                      for _p, body in ad_calls if _p != far.PATH_PANORAMA),
                  str([b.split('&')[0] for p, b in ad_calls if p != far.PATH_PANORAMA][:2]))
            check("广告落盘：farm_ad 段与打卡/签到/宝箱数据共存",
                  checkin_mod.load_state().get("farm_ad", {}).get("claimed") == 4
                  and bool(checkin_mod.load_state().get("farm_giftbox"))
                  and bool(checkin_mod.load_state().get("farm_signin")),
                  str(sorted(checkin_mod.load_state())))

            # ---- 农场鸟巢 ----
            nest_preview = build_preview(ctx, {"id": "farm.nest", "params": {}})
            check("鸟巢预演：可执行，且只列 1 条只读 nestlist（后面几条 collect 要看实时存量）",
                  nest_preview.sendable and len(nest_preview.requests) == 1,
                  f"{nest_preview.sendable} / {len(nest_preview.requests)}")
            check("鸟巢预演：判据写成 currCount，不是 status",
                  any("currCount" in line for line in nest_preview.notes),
                  str(nest_preview.notes)[:80])
            check("鸟巢预演：说明 status 三种取值（0 飞行中 / 1 已满 / 2 空巢）",
                  any("status=2" in line and "空巢" in line for line in nest_preview.notes),
                  str(nest_preview.notes)[-70:])
            check("鸟巢预演：token 已打码",
                  "703688000000002" not in json.dumps(nest_preview.requests, ensure_ascii=False),
                  str(nest_preview.requests[0].get("body"))[:30])

            nest_calls: list[tuple[str, str]] = []
            after_collect = [
                {"itemId": 201001, "limitCount": 10, "currCount": 0, "status": 0,
                 "flySpeed": 55000, "flyDistance": 0, "flyStartTime": 1792415510788,
                 "nestConfig": {"distance": 12000000}},
                {"itemId": 201002, "limitCount": 5, "currCount": 0, "status": 0,
                 "flySpeed": 55000, "flyDistance": 0, "flyStartTime": 1792415510788,
                 "nestConfig": {"distance": 12000000}},
                {"itemId": 202001, "limitCount": 2, "currCount": 0, "status": 2,
                 "flySpeed": 0, "flyDistance": 0, "flyStartTime": 0,
                 "nestConfig": {"distance": 12000000}}]

            def fake_nest(endpoint: str, body: str, *, timeout: float = 25,
                          use_proxy: bool = False):
                nest_calls.append((endpoint, body))
                if endpoint == fnest.PATH_LIST:
                    return 200, json.dumps({"result": 1, "messages": [
                        {"msg_type": 466, "unlockLevel": 20, "unlockSweetness": 930,
                         "nestList": [
                             # 已满
                             {"itemId": 201001, "limitCount": 10, "currCount": 10,
                              "status": 1, "flySpeed": 55000, "flyDistance": 0,
                              "flyStartTime": 0, "nestConfig": {"distance": 12000000}},
                             # 飞行中，但已经有 2 件 —— 判 status 就会漏掉它
                             {"itemId": 201002, "limitCount": 5, "currCount": 2,
                              "status": 0, "flySpeed": 55000, "flyDistance": 7260000,
                              "flyStartTime": 1792415510788,
                              "nestConfig": {"distance": 12000000}},
                             # 空巢，永远不收
                             {"itemId": 202001, "limitCount": 2, "currCount": 0,
                              "status": 2, "flySpeed": 0, "flyDistance": 0,
                              "flyStartTime": 0, "nestConfig": {"distance": 12000000}}]}]})
                got_id, got_count = (201001, 10) if "item_id=201001" in body else (201002, 2)
                return 200, json.dumps({"result": 1, "messages": [
                    {"msg_type": 466, "nestList": after_collect},
                    {"msg_type": 102, "op_time": 1792415510792,
                     "farm_id": "985100000000001",
                     "warehouses": [{"category": 1, "items_inc": [
                         {"item_id": got_id, "count": got_count}]}]}]})

            real_nest_transport = fnest.TRANSPORT
            fnest.TRANSPORT = fake_nest
            try:
                nest_outcome = execute(nest_preview, ctx)
            finally:
                fnest.TRANSPORT = real_nest_transport
            nest_collects = [body for path, body in nest_calls if path == fnest.PATH_COLLECT]
            check("鸟巢执行：1 条 nestlist + 2 条 collect（只收 currCount>0 的两巢）",
                  nest_outcome.ok and len(nest_collects) == 2
                  and sum(1 for p, _b in nest_calls if p == fnest.PATH_LIST) == 1,
                  f"{len(nest_collects)} collect / {len(nest_calls)} 总请求")
            check("鸟巢执行：飞行中「有 2 件」的巢也被收（判 currCount 而不是 status=1）",
                  any("item_id=201002" in body for body in nest_collects),
                  str([b.split('&')[0] for b in nest_collects]))
            check("鸟巢执行：空巢（status=2）一个请求都不发",
                  all("item_id=202001" not in body for body in nest_collects),
                  str([b.split('&')[0] for b in nest_collects]))
            check("鸟巢执行：collect 的 body 只有 item_id + 签名四件套",
                  all(set(part.split("=")[0] for part in body.split("&"))
                      == {"item_id", "access_token", "fv", "ts", "sig"}
                      for body in nest_collects),
                  str(nest_collects[0].split("&")[0] if nest_collects else ""))
            check("鸟巢执行：件数按响应 items_inc 累计（10+2=12），不按巢数估",
                  "12" in str(nest_outcome.lines),
                  str(nest_outcome.lines))
            nest_state = checkin_mod.load_state()
            check("鸟巢落盘：farm_nest 段与打卡/签到/宝箱/广告数据共存",
                  nest_state.get("farm_nest", {}).get("collected") == 2
                  and bool(nest_state.get("farm_ad")) and bool(nest_state.get("farm_giftbox"))
                  and bool(nest_state.get("farm_signin")),
                  str(sorted(nest_state)))

            # ---- 农场市场（刷新点来自服务端 / 按名单买 / 金币下限兜底）----
            market_preview = build_preview(ctx, {"id": "farm.market", "params": {}})
            check("市场预演：可执行，且只列 1 条只读 market/query（买几格要看实时货架）",
                  market_preview.sendable and len(market_preview.requests) == 1,
                  f"{market_preview.sendable} / {len(market_preview.requests)}")
            market_request = (market_preview.requests or [{}])[0]
            check("市场预演：明文 d 是 POST&/v1/game/farm/market/query&…（前缀没重复）",
                  "POST&/v1/game/farm/market/query&"
                  in str(market_request.get("signing") or ""),
                  str(market_request.get("signing"))[:70])
            check("市场预演：说明 `id` 是槽位号、`coin` 是整格总价",
                  any("槽位号" in line for line in market_preview.notes)
                  and any("总价" in line for line in market_preview.notes),
                  str(market_preview.notes)[:100])
            check("市场预演：说明刷新点来自 next_refresh_time（不猜周期）",
                  any("next_refresh_time" in line for line in market_preview.notes),
                  str(market_preview.notes)[:80])
            check("市场预演：展示用的 request_text / signing 已打码（body 是真实发包值）",
                  "selftest-token" not in str(market_request.get("request_text") or "")
                  and "selftest-token" not in str(market_request.get("signing") or ""),
                  str(market_request.get("request_text"))[:60])

            market_calls: list[tuple[str, str]] = []

            def fake_market(endpoint: str, body: str, *, timeout: float = 25,
                            use_proxy: bool = False):
                market_calls.append((endpoint, body))
                if endpoint == fmkt.PATH_QUERY:
                    return 200, json.dumps(fmkt.FIXTURE_QUERY)
                if endpoint == fmkt.PATH_PANORAMA:
                    return 200, json.dumps(fmkt.FIXTURE_PANORAMA)
                return 200, json.dumps(fmkt.FIXTURE_BUY)

            real_market_transport = fmkt.TRANSPORT
            real_watch_override = fmkt.WATCH_PATH_OVERRIDE
            watch_file = tmp / "market_watch.json"
            fmkt.WATCH_PATH_OVERRIDE = watch_file
            fmkt.save_watch({"enabled": True, "min_gold_keep": 500,
                             "items": [{"item_id": 201003}]})
            fmkt.TRANSPORT = fake_market
            try:
                market_outcome = execute(market_preview, ctx)
                market_calls_snapshot = list(market_calls)
                market_state = dict(checkin_mod.load_state().get("farm_market") or {})

                # 金币下限挡住：余额 72950、下限 999999 → 只查不发买
                fmkt.save_watch({"enabled": True, "min_gold_keep": 999999,
                                 "items": [{"item_id": 201003}]})
                market_calls.clear()
                blocked_outcome = execute(build_preview(
                    ctx, {"id": "farm.market", "params": {}}), ctx)
                blocked_calls = list(market_calls)

                # 名单动作（纯本地写，静默保存）
                add_preview = build_preview(ctx, {
                    "id": "farm.market.watch",
                    "params": {"item_id": "204023", "op": "add"}})
                add_outcome = execute(add_preview, ctx)
                keep_preview = build_preview(ctx, {
                    "id": "farm.market.keep", "params": {"min_gold_keep": "1200"}})
                keep_outcome = execute(keep_preview, ctx)
                saved_watch = fmkt.load_watch()
            finally:
                fmkt.TRANSPORT = real_market_transport
                fmkt.WATCH_PATH_OVERRIDE = real_watch_override

            check("市场执行：query + panorama + buy 三条（只买名单里的那一格）",
                  market_outcome.ok
                  and [path for path, _b in market_calls_snapshot]
                  == [fmkt.PATH_QUERY, fmkt.PATH_PANORAMA, fmkt.PATH_BUY],
                  str([path for path, _b in market_calls_snapshot]))
            buy_bodies = [body for path, body in market_calls_snapshot
                          if path == fmkt.PATH_BUY]
            check("市场执行：buy 的 body 是 `id=4`（槽位号），不是 item_id=201003",
                  buy_bodies and "id=4" in buy_bodies[0]
                  and "item_id" not in buy_bodies[0],
                  buy_bodies[0] if buy_bodies else "")
            check("市场落盘：farm_market 段记了 1 格 / 9 金币 / 刷新点",
                  market_state.get("gold_spent") == 9
                  and len(market_state.get("buys") or []) == 1
                  and market_state.get("next_refresh_ms") == 1792422000000,
                  str({k: market_state.get(k) for k in
                       ("gold_spent", "next_refresh_ms")}))
            check("市场落盘：与打卡/签到/宝箱/广告/鸟巢数据共存",
                  bool(checkin_mod.load_state().get("farm_market"))
                  and bool(checkin_mod.load_state().get("farm_nest"))
                  and bool(checkin_mod.load_state().get("farm_signin")),
                  str(sorted(checkin_mod.load_state())))
            check("金币下限：余额 72950 < 下限 999999 → 一条 buy 都不发",
                  [path for path, _b in blocked_calls]
                  == [fmkt.PATH_QUERY, fmkt.PATH_PANORAMA]
                  and not (blocked_outcome.ok is False and blocked_outcome.errors),
                  f"{[p for p, _b in blocked_calls]} / {blocked_outcome.summary()}")
            check("名单动作：加入是纯本地写（local=True、0 请求、可静默执行）",
                  add_preview.local and not add_preview.requests and add_preview.sendable
                  and add_outcome.ok, f"{add_preview.local} / {add_outcome.summary()}")
            check("名单动作：加入后名单里有炸猪排、金币下限改成 1200",
                  any(entry["item_id"] == 204023 for entry in saved_watch["items"])
                  and saved_watch["min_gold_keep"] == 1200,
                  str(saved_watch))
            check("名单动作：改金币下限同样是纯本地写",
                  keep_preview.local and not keep_preview.requests and keep_outcome.ok,
                  keep_outcome.summary())

            # ---- 神秘商店（2026-10-31：彩券 / 水晶兑换，手动 + 按名单 + 扭蛋券保底）----
            real_shop_transport = fss.TRANSPORT
            real_shop_watch = fss.WATCH_PATH_OVERRIDE
            shop_watch_file = tmp / "secretshop_watch.json"
            fss.WATCH_PATH_OVERRIDE = shop_watch_file
            fss.save_watch({"enabled": True, "gacha": True, "coupon_floor": 1,
                            "crystal_floor": 1})
            shop_calls: list[tuple[str, str]] = []

            def fake_shop(endpoint: str, body: str, *, timeout: float = 25,
                          use_proxy: bool = False):
                shop_calls.append((endpoint, body))
                if endpoint == fss.PATH_SHOP:
                    return 200, json.dumps(fss.FIXTURE_SHOP)
                return 200, json.dumps(fss.FIXTURE_BUY)

            fss.TRANSPORT = fake_shop
            # 落盘必须走临时状态文件 —— 早前调试曾把抓包夹具写进真实
            # checkin_state.json，页面上凭空冒出 4 件假商品（用户实拍）。
            check("神秘商店自检：落盘走临时 checkin_state.json（不碰真实账号文件）",
                  Path(checkin_mod.state_path()) == state_file,
                  str(checkin_mod.state_path()))
            # 货币库存来自真实库存库；自检库里没有 910/911 这两族（配置表
            # category=3/4 的虚拟货币），这里给一份够用的假库存，
            # 断言才不依赖「当时账上有多少张券」——余额一变自检就红是不对的。
            real_shop_stock = fss.stock_of
            fss.stock_of = lambda _store: {iid: 50 for iid in fss.CURRENCY_IDS}
            try:
                shop_query = build_preview(ctx, {"id": "farm.secretshop.query", "params": {}})
                check("神秘商店预演：只刷新是 1 条只读 secretshop（一条兑换都不发）",
                      shop_query.sendable and len(shop_query.requests) == 1
                      and fss.PATH_SHOP in str(shop_query.requests[0].get("signing") or ""),
                      f"{shop_query.sendable} / {len(shop_query.requests)}")
                shop_query_done = execute(shop_query, ctx)
                shop_calls.clear()
                shop_state = dict(checkin_mod.load_state().get("farm_secretshop") or {})
                check("神秘商店：只刷新后落盘 4 件商品（彩券 2 + 水晶 2）",
                      shop_query_done.ok and len(shop_state.get("offers") or []) == 4,
                      str(len(shop_state.get("offers") or [])))
                _ss_rows = {str(r["key"]): r for r in checkin_rows(ctx)
                            if str(r["key"]).startswith("farm-secretshop")}
                check("神秘商店操作行拆两行（开关保底 / 刷新兑换），不挤成狭长一条",
                      set(_ss_rows) == {"farm-secretshop", "farm-secretshop-list"}
                      and not _ss_rows["farm-secretshop"].get("buttons")
                      and len(_ss_rows["farm-secretshop-list"].get("buttons") or []) == 2
                      and not _ss_rows["farm-secretshop-list"].get("inputs"),
                      str(sorted(_ss_rows)))
                check("物品卡片可点：已在名单 → 点击移出，未在 → 点击加入（纯本地写）",
                      len(fss.pool_rows({}, {"items": [{"item_id": 901001}]})) == 31
                      and fss.pool_rows({}, {"items": [{"item_id": 901001}]})[0]["action"]
                      ["params"]["op"] == "remove"
                      and fss.pool_rows({}, {})[0]["action"]["params"]["op"] == "add",
                      str(fss.pool_rows({}, {})[0].get("action")))

                # 手动兑换：不在列表的 903001 拦下；列表里的扭蛋券（够钱）出请求
                miss = build_preview(ctx, {"id": "farm.secretshop.buy",
                                           "params": {"shop": 1, "item_id": "903001"}})
                check("手动兑换：不在上次商店列表里 → 本地拦下、一条都不发",
                      not miss.sendable and not miss.requests,
                      str(miss.problems[:1]))
                manual = build_preview(ctx, {"id": "farm.secretshop.buy",
                                             "params": {"shop": 1, "item_id": "200005"}})
                manual_body = str((manual.requests or [{}])[0].get("body") or "")
                check("手动兑换：body 是 `type=1&item_id=200005&rainbow_coin=0`（抓包逐字）",
                      manual.sendable and manual_body.startswith(
                          "type=1&item_id=200005&rainbow_coin=0&"),
                      manual_body[:70])
                check("手动兑换：预演里写明花什么、还剩几次",
                      any("花" in line for line in manual.lines), str(manual.lines[:1]))
                manual_done = execute(manual, ctx)
                manual_calls = list(shop_calls)
                shop_calls.clear()
                check("手动兑换：真发了 1 条 buy，回执里的到手物品进 lines",
                      manual_done.ok and len(manual_calls) == 1
                      and manual_calls[0][0] == fss.PATH_BUY,
                      f"{len(manual_calls)} / {manual_done.lines}")

                # 自动一轮：拉商店 → 按名单 + 保底换（FIN 里扭蛋券不限次）
                auto_preview = build_preview(ctx, {"id": "farm.secretshop", "params": {}})
                check("自动兑换预演：可执行，第一条是只读 secretshop",
                      auto_preview.sendable and len(auto_preview.requests) == 1,
                      str(auto_preview.problems[:1]))
                auto_done = execute(auto_preview, ctx, sink=lambda _t: None)
                auto_calls = list(shop_calls)
                shop_calls.clear()
                auto_state = dict(checkin_mod.load_state().get("farm_secretshop") or {})
                check("自动兑换：拉 1 条 secretshop + 至少 1 条 buy（扭蛋券不限次，够就换）",
                      auto_done.ok and auto_calls
                      and auto_calls[0][0] == fss.PATH_SHOP
                      and any(path == fss.PATH_BUY for path, _b in auto_calls),
                      str([p for p, _b in auto_calls]))
                check("自动兑换：落盘里有 buys（页面/命令行都看这一段）",
                      bool(auto_state.get("buys")), str(auto_state.get("buys"))[:80])
                check("自动兑换：`rainbow_coin` 恒 0（绝不用彩虹币补差价）",
                      all("rainbow_coin=0" in body for path, body in auto_calls
                          if path == fss.PATH_BUY),
                      str([b[:40] for _p, b in auto_calls]))

                # 总开关关掉 → 一条都不发
                fss.save_watch({"enabled": False, "gacha": True})
                off_preview = build_preview(ctx, {"id": "farm.secretshop", "params": {}})
                shop_calls.clear()
                off_done = execute(off_preview, ctx, sink=lambda _t: None)
                check("总开关关着：本地拦下，一条请求都不发",
                      not off_preview.sendable and not shop_calls
                      and bool(off_done.errors), str(off_preview.problems[:1]))

                # 名单 / 保底：纯本地写
                fss.save_watch({"enabled": True, "gacha": True})
                add_shop = build_preview(ctx, {"id": "farm.secretshop.watch",
                                               "params": {"item_id": "903001", "op": "add"}})
                add_done = execute(add_shop, ctx)
                floors = build_preview(ctx, {"id": "farm.secretshop.floors",
                                             "params": {"gacha": "0", "coupon_floor": "7",
                                                        "crystal_floor": "9"}})
                floors_done = execute(floors, ctx)
                saved_shop_watch = fss.load_watch()
                check("名单动作：加入是纯本地写（local、0 请求、可静默执行）",
                      add_shop.local and not add_shop.requests and add_done.ok,
                      add_shop.problems[:1])
                check("名单动作：904 → 名单里有木板，且不碰扭蛋券开关",
                      any(entry["item_id"] == 903001
                          for entry in saved_shop_watch["items"]),
                      str(saved_shop_watch["items"]))
                check("保底动作：扭蛋券关掉 + 彩券 7 / 水晶 9 落盘（纯本地写）",
                      floors.local and floors_done.ok
                      and saved_shop_watch["gacha"] is False
                      and saved_shop_watch["coupon_floor"] == 7
                      and saved_shop_watch["crystal_floor"] == 9,
                      str(saved_shop_watch))
            finally:
                fss.TRANSPORT = real_shop_transport
                fss.WATCH_PATH_OVERRIDE = real_shop_watch
                fss.stock_of = real_shop_stock

            # ---- 小动物找物品（全景 msg_type=16 订单池 / 按名单完成或取消）----
            npc_preview = build_preview(ctx, {"id": "farm.npc", "params": {}})
            check("小动物预演：可执行，只列 1 条只读 panorama（订单池不额外查询）",
                  npc_preview.sendable and len(npc_preview.requests) == 1,
                  f"{npc_preview.sendable} / {len(npc_preview.requests)}")
            check("小动物预演：说明 `appear_left_time` 是「还有多久到场」、未到场回 20095",
                  any("还有多久到场" in line or "还没到场" in line
                      for line in npc_preview.notes), str(npc_preview.notes)[:80])
            check("小动物预演：说明完成 / 取消后服务端立刻补一单到同槽位",
                  any("补一单" in line for line in npc_preview.notes),
                  str(npc_preview.notes)[-70:])
            check("小动物预演：说明 rainbow_coin 恒为 0、缺货在本地拦下",
                  any("rainbow_coin" in line and "彩虹币" in line
                      for line in npc_preview.notes), str(npc_preview.notes)[-70:])

            npc_calls: list[tuple[str, str]] = []
            raw_pool_orders = json.loads(fnpc.FIXTURE_POOL)["orders"]
            arrived_response = {"result": 1, "messages": [
                {"msg_type": 2},
                {"msg_type": 16, "op_time": fnpc.FIXTURE_NOW_MS, "orders": [
                    {**raw_pool_orders[0], "time": fnpc.FIXTURE_NOW_MS - 60_000},
                    {**raw_pool_orders[1], "time": fnpc.FIXTURE_NOW_MS - 120_000}]},
                dict(json.loads(fnpc.FIXTURE_STOCK), msg_type=3)]}

            def fake_npc(endpoint: str, body: str, *, timeout: float = 25,
                         use_proxy: bool = False):
                npc_calls.append((endpoint, body))
                if endpoint == fnpc.PATH_PANORAMA:
                    return 200, json.dumps(arrived_response)
                if endpoint == fnpc.PATH_COMPLETE:
                    return 200, fnpc.FIXTURE_COMPLETE
                return 200, fnpc.FIXTURE_REFUSE

            real_npc_transport = fnpc.TRANSPORT
            real_npc_watch = fnpc.WATCH_PATH_OVERRIDE
            fnpc.TRANSPORT = fake_npc
            fnpc.WATCH_PATH_OVERRIDE = tmp / "npc_order_watch.json"
            fnpc.save_watch({"enabled": True, "items": [{"item_id": 202003}]})
            try:
                npc_outcome = execute(npc_preview, ctx)
                npc_paths = [path for path, _b in npc_calls]
                npc_calls_snapshot = list(npc_calls)
                npc_state = dict(checkin_mod.load_state().get("farm_npc") or {})

                fnpc.save_watch({"enabled": True, "items": []})
                npc_calls.clear()
                empty_npc_preview = build_preview(ctx, {"id": "farm.npc", "params": {}})
                empty_npc_outcome = execute(empty_npc_preview, ctx)
                empty_npc_paths = [path for path, _b in npc_calls]

                add_npc = build_preview(ctx, {"id": "farm.npc.watch",
                                              "params": {"item_id": "204015", "op": "add"}})
                add_npc_outcome = execute(add_npc, ctx)
                saved_npc_watch = fnpc.load_watch()
            finally:
                fnpc.TRANSPORT = real_npc_transport
                fnpc.WATCH_PATH_OVERRIDE = real_npc_watch

            check("小动物执行：panorama → complete → refuse 三条（两单都已到场）",
                  npc_outcome.ok and npc_paths == [fnpc.PATH_PANORAMA, fnpc.PATH_COMPLETE,
                                                   fnpc.PATH_REFUSE], str(npc_paths))
            check("小动物执行：完成 body 里 rainbow_coin=0（绝不花彩虹币）",
                  any("rainbow_coin=0" in body for path, body in npc_calls_snapshot
                      if path == fnpc.PATH_COMPLETE),
                  str([b for p, b in npc_calls_snapshot
                       if p == fnpc.PATH_COMPLETE])[:80])
            check("小动物落盘：farm_npc 段 1 完成 / 1 取消 / +75 金币",
                  len(npc_state.get("completed") or []) == 1
                  and len(npc_state.get("refused") or []) == 1
                  and npc_state.get("gold_inc") == 75,
                  f'{len(npc_state.get("completed") or [])}/'
                  f'{len(npc_state.get("refused") or [])}/{npc_state.get("gold_inc")}')
            check("小动物落盘：与市场/鸟巢/签到数据共存",
                  bool(checkin_mod.load_state().get("farm_market"))
                  and bool(checkin_mod.load_state().get("farm_npc")),
                  str(sorted(checkin_mod.load_state())))
            check("小动物名单空：只发 1 条只读 panorama，0 条写",
                  empty_npc_paths == [fnpc.PATH_PANORAMA] and empty_npc_outcome.ok,
                  str(empty_npc_paths))
            check("小动物名单动作：加入是纯本地写（0 请求、可静默执行）",
                  add_npc.local and not add_npc.requests and add_npc.sendable
                  and add_npc_outcome.ok, f"{add_npc.local} / {add_npc_outcome.summary()}")
            check("小动物名单动作：加入后名单里有白糖",
                  any(entry["item_id"] == 204015 for entry in saved_npc_watch["items"]),
                  str(saved_npc_watch))

            # ---- 果园花圃：一键 + 逐棵行（2026-10-30 参考农田改版，大下拉已删）----
            ops_now = ops_rows(ctx)
            orchard_bulk = ops_now.get("orchard") or {}
            orchard_rows = ops_now.get("orchard_rows") or []
            check("一键行挂在 ops_rows（key farm-orchard / farm-hive），checkin_rows 不再有它们",
                  orchard_bulk.get("key") == "farm-orchard"
                  and (ops_now.get("hive") or {}).get("key") == "farm-hive"
                  and all(row.get("key") not in ("farm-orchard", "farm-hive")
                          for row in checkin_rows(ctx)),
                  str([row.get("key") for row in checkin_rows(ctx)]))
            check("一键行 hint 写清数量（可收 / 待复活 / 枯竭）+ 有「收全部可收」按钮",
                  "可收 1" in str(orchard_bulk.get("hint"))
                  and "待复活 1" in str(orchard_bulk.get("hint"))
                  and any("收全部可收" in b.get("label") for b in orchard_bulk.get("buttons") or []),
                  str(orchard_bulk.get("hint")))
            check("逐棵行：一棵一行（按钮自带 point，不再靠 59 项大下拉传值）",
                  [row.get("key") for row in orchard_rows] == ["farm-orchard-tree-9001",
                                                              "farm-orchard-tree-9002"]
                  and all(b["action"]["params"].get("point") == "tree:9001"
                          for row in orchard_rows
                          if row.get("key") == "farm-orchard-tree-9001"
                          for b in row.get("buttons") or []),
                  str([row.get("key") for row in orchard_rows]))
            _tree_groups_ck = ops_now.get("orchard_groups") or []
            check("逐棵行按**品种**分组（一个品种一块：标题写名字+数量，行按地的位置排）",
                  len(_tree_groups_ck) == 1
                  and _tree_groups_ck[0]["key"] == f"fruit_trees-106001"
                  and "苹果树（106001） · 2 棵" in _tree_groups_ck[0]["title"]
                  and [row.get("key") for row in _tree_groups_ck[0]["rows"]]
                  == ["farm-orchard-tree-9001", "farm-orchard-tree-9002"],
                  str([(group.get("key"), group.get("title"),
                        [row.get("key") for row in group["rows"]])
                       for group in _tree_groups_ck]))
            # 稳定性回归：行序只由「品种 + 地上的位置」决定，状态不参与排序。
            # 旧实现按状态排（待复活最前），一棵树一成熟整块行序就变 → 渲染层只能重建。
            _by_pos = [f"farm-orchard-tree-{one['id']}" for one in
                       sorted(fte.views(fte.KIND_TREE, fte.rows_of(ctx.store, fte.KIND_TREE)),
                              key=lambda one: (one["item_id"], one["y"] or 0,
                                               one["x"] or 0, one["id"] or 0))]
            check("行序 = 品种 + 地的位置（状态不参与排序，换状态不重排）",
                  [row.get("key") for row in orchard_rows] == _by_pos
                  and _by_pos == ["farm-orchard-tree-9001", "farm-orchard-tree-9002"],
                  f"{[row.get('key') for row in orchard_rows]} vs {_by_pos}")
            _orch_by_key = {row.get("key"): row for row in orchard_rows}
            check("行 hint = 状态 + 收获次数（待复活的那棵写「枯萎 · 待复活 ｜ 已收 3/4 次」）",
                  "枯萎 · 待复活" in _orch_by_key["farm-orchard-tree-9002"]["hint"]
                  and "已收 3/4 次" in _orch_by_key["farm-orchard-tree-9002"]["hint"]
                  and "可收（" in _orch_by_key["farm-orchard-tree-9001"]["hint"],
                  str([row.get("hint") for row in orchard_rows]))
            check("待复活的树：复活 + 请好友 + 砍伐 三个按钮在同一行（砍伐是 danger 色）",
                  [b["action"]["id"] for b in
                   _orch_by_key["farm-orchard-tree-9002"].get("buttons") or []]
                  == ["farm.orchard.revive", "farm.orchard.request", "farm.orchard.clean"]
                  and _orch_by_key["farm-orchard-tree-9002"]["buttons"][-1]["tone"] == "danger",
                  str([(row.get("key"), [b["action"]["id"] for b in row.get("buttons") or []])
                       for row in orchard_rows]))
            _bush_rows_ck = ops_now.get("orchard_bush_rows") or []
            check("花丛也每丛一行（枯竭的那丛给复活/请好友/砍伐，写「花蜜 0/250」）",
                  [row.get("key") for row in _bush_rows_ck] == ["farm-orchard-bush-9003"]
                  and "花蜜 0/250" in _bush_rows_ck[0]["hint"]
                  and [b["action"]["id"] for b in _bush_rows_ck[0].get("buttons") or []]
                  == ["farm.orchard.revive", "farm.orchard.request", "farm.orchard.clean"],
                  str([(row.get("key"), row.get("hint"),
                        [b["label"] for b in row.get("buttons") or []])
                       for row in _bush_rows_ck]))
            ostr = orchard_bulk
            o_all = build_preview(ctx, {"id": "farm.orchard.harvest_all", "params": {}})
            check("「收全部可收」不设上限：预演里没有「其余 N 棵下一轮」",
                  ORCHARD_MAX_PER_ROUND == 0
                  and any("这一轮收" in line for line in o_all.lines)
                  and not any("下一轮" in line for line in o_all.lines),
                  str(o_all.lines[:3]))

            def _orc(action_id: str, point: str) -> Preview:
                return build_preview(ctx, {"id": action_id, "params": {"point": point}})

            harvest_one = _orc("farm.orchard.harvest", "tree:9001")
            hreq = (harvest_one.requests or [{}])[0]
            check("收获预演：1 条 fruit/harvest，item_id 是**产物** 205001（不是树的 106001）",
                  harvest_one.sendable and hreq.get("path") == fte.PATH_TREE_HARVEST
                  and int((hreq.get("params") or {}).get("item_id") or 0) == 205001
                  and int((hreq.get("params") or {}).get("tree_id") or 0) == 9001,
                  str(hreq.get("params")))
            check("收获预演：notes 写明 item_id 交的是产物（苹果 205001）",
                  any("产物" in line for line in harvest_one.notes),
                  str(harvest_one.notes)[:80])
            bush_harvest = _orc("farm.orchard.harvest", "bush:9003")
            check("花丛点「收获」→ 本地就拦下（花丛没有收获，花蜜在蜂箱）",
                  not bush_harvest.sendable and not bush_harvest.requests
                  and any("花丛没有「收获」" in p for p in bush_harvest.problems),
                  str(bush_harvest.problems))
            dead_harvest = _orc("farm.orchard.harvest", "tree:9002")
            check("枯萎的树点「收获」→ 本地就拦下，一条请求都不排",
                  not dead_harvest.sendable and not dead_harvest.requests,
                  str(dead_harvest.problems))
            revive_one = _orc("farm.orchard.revive", "tree:9002")
            rreq = (revive_one.requests or [{}])[0]
            _fid = str(fte.farm_id_of(ctx.store))
            check("复活预演：tree/revive + 自己的 revive_farm_id（从库里快照取）",
                  revive_one.sendable and rreq.get("path") == fte.PATH_TREE_REVIVE
                  and str((rreq.get("params") or {}).get("revive_farm_id") or "") == _fid != "",
                  f"{_fid} / {rreq.get('params')}")
            request_one = _orc("farm.orchard.request", "tree:9002")
            qreq = (request_one.requests or [{}])[0]
            check("请好友复活：tree/requestRevive，body 只有 id（不消耗自己的机会）",
                  request_one.sendable and qreq.get("path") == fte.PATH_TREE_REQUEST
                  and list((qreq.get("params") or {})) == ["id"],
                  str(qreq.get("params")))
            clean_one = _orc("farm.orchard.clean", "bush:9003")
            creq = (clean_one.requests or [{}])[0]
            check("砍花丛：flowerbush/clean，优先用万能绑定园艺刀 901007（不是铁铲）",
                  clean_one.sendable and creq.get("path") == fte.PATH_BUSH_CLEAN
                  and int((creq.get("params") or {}).get("cost_item_id") or 0) == 901007,
                  str(creq.get("params")))
            check("砍伐 body 与客户端同形：rainbow_coin=0 / clean_tree_new=1 / 带 item_id",
                  (creq.get("params") or {}).get("rainbow_coin") == 0
                  and (creq.get("params") or {}).get("clean_tree_new") == 1
                  and int((creq.get("params") or {}).get("item_id") or 0) == 108001,
                  str(creq.get("params")))
            no_target = build_preview(ctx, {"id": "farm.orchard.revive", "params": {}})
            check("没选目标 → 预演就报错（不让空点把默认第一项发出去）",
                  not no_target.sendable and not no_target.requests,
                  str(no_target.problems))

            # 工具清零后：砍伐必须本地拦下（省得白挨一次服务端错误）
            ctx.store.update_row("farm_warehouse_item",
                                 {"category": 2, "item_id": 901007}, {"count": 0},
                                 endpoint="selftest", note="果园自检：把绑定园艺刀清零")
            blocked_clean = _orc("farm.orchard.clean", "tree:9001")
            check("仓库没工具 → 砍伐本地拦下（一条都不发）",
                  not blocked_clean.sendable and not blocked_clean.requests
                  and any("缺工具" in p for p in blocked_clean.problems),
                  str(blocked_clean.problems))
            ctx.store.update_row("farm_warehouse_item",
                                 {"category": 2, "item_id": 901007}, {"count": 2},
                                 endpoint="selftest", note="果园自检：工具还回去")

            # 真执行（假 TRANSPORT）：收获 → 回写 collect_count+1；砍伐 → 删行
            orchard_calls: list[tuple[str, str]] = []

            def fake_terrain(path, body, *, timeout=15, use_proxy=False):
                orchard_calls.append((path, body))
                return 200, json.dumps({"result": 1, "error_msg": "", "messages": []},
                                       ensure_ascii=False)

            real_terrain = fte.TRANSPORT
            fte.TRANSPORT = fake_terrain
            try:
                got = execute(harvest_one, ctx, sink=lambda _t: None)
                harvest_paths = [p for p, _b in orchard_calls]
                harvested_rows = fte.rows_of(ctx.store, fte.KIND_TREE)
                after_harvest = next(r for r in harvested_rows
                                     if int(r.get("id") or 0) == 9001)
                cleaned = execute(clean_one, ctx, sink=lambda _t: None)
                left_bushes = fte.rows_of(ctx.store, fte.KIND_BUSH)
            finally:
                fte.TRANSPORT = real_terrain
            check("执行收获：只发 1 条 fruit/harvest",
                  got.ok and got.sent == 1
                  and harvest_paths == [fte.PATH_TREE_HARVEST],
                  f"{got.summary()} / {harvest_paths}")
            check("执行收获：受理后才回写 collect_count 1 → 2，并重算 produce_start_time",
                  int(after_harvest.get("collect_count") or 0) == 2
                  and int(after_harvest.get("product_status") or 0) == 0,
                  str({k: after_harvest.get(k) for k in
                       ("collect_count", "product_status", "produce_start_time")}))
            check("执行砍伐：受理后那一丛从库里消失（服务端那边也没有了）",
                  cleaned.ok and not left_bushes,
                  f"{cleaned.summary()} / 剩 {len(left_bushes)} 丛")

            # ---- 蜂箱：收蜂糖（body 逐字取 2026-10-29 抓包）----
            hive_bulk_ck = ops_now.get("hive") or {}
            hive_rows_ck = ops_now.get("hive_rows") or []
            check("逐箱行：每只一行（满箱 9101 有「收蜂糖」，空箱 9102 也有一行但没按钮）",
                  [row.get("key") for row in hive_rows_ck] == ["farm-hive-9101",
                                                              "farm-hive-9102"]
                  and [b["action"]["params"].get("point") for b in
                       (hive_rows_ck[0].get("buttons") or [])] == ["hive:9101"]
                  and not (hive_rows_ck[1].get("buttons") or [])
                  and "还差 100" in hive_rows_ck[1]["hint"],
                  str([(row.get("key"), [b["label"] for b in row.get("buttons") or []])
                       for row in hive_rows_ck]))
            check("蜂箱一键行 hint 说清「满箱可收几只」",
                  "满箱可收 1" in str(hive_bulk_ck.get("hint")),
                  str(hive_bulk_ck.get("hint")))

            hive_one = _orc("farm.hive.harvest", "hive:9101")
            hreq_hive = (hive_one.requests or [{}])[0]
            check("收蜂糖预演：`beehive/harvest` + `beehive_id` + `item_id=211001`"
                  "（**不是**蜂箱自己的 107001）",
                  hive_one.sendable and hreq_hive.get("path") == fte.PATH_BEEHIVE_HARVEST
                  and int((hreq_hive.get("params") or {}).get("beehive_id") or 0) == 9101
                  and int((hreq_hive.get("params") or {}).get("item_id") or 0) == 211001,
                  str(hreq_hive.get("params")))
            check("收蜂糖预演：notes 写明字段名是 `beehive_id`（不是 `id`）",
                  any("beehive_id" in line for line in hive_one.notes),
                  str(hive_one.notes)[:90])
            hive_none = _orc("farm.hive.harvest", "hive:9102")
            check("空箱点「收蜂糖」→ 本地拦下，一条请求都不排",
                  not hive_none.sendable and not hive_none.requests
                  and any("还没满箱" in p for p in hive_none.problems),
                  str(hive_none.problems))

            auto_hive = build_preview(ctx, {"id": "farm.hive.auto", "params": {}})
            check("自动口径：只排满箱那 1 只（空箱 9102 不进预演）",
                  auto_hive.sendable and len(auto_hive.requests) == 1
                  and (auto_hive.targets or {}).get("ids") == [9101],
                  str(auto_hive.targets))

            hive_calls: list[tuple[str, str]] = []

            def fake_hive(path, body, *, timeout=15, use_proxy=False):
                hive_calls.append((path, body))
                return 200, json.dumps({"result": 1, "error_msg": "", "messages": []},
                                       ensure_ascii=False)

            fte.TRANSPORT = fake_hive
            try:
                hive_got = execute(hive_one, ctx, sink=lambda _t: None)
                hive_after = {int(row["id"]): row
                              for row in fte.rows_of(ctx.store, fte.KIND_HIVE)}
            finally:
                fte.TRANSPORT = real_terrain
            check("执行收蜂糖：只发 1 条 `beehive/harvest`，受理后箱内存蜜回写成 0",
                  hive_got.ok and hive_got.sent == 1
                  and [path for path, _body in hive_calls] == [fte.PATH_BEEHIVE_HARVEST]
                  and int((hive_after.get(9101) or {}).get("collect_count") or 0) == 0,
                  f"{hive_got.summary()} / "
                  f"collect_count={(hive_after.get(9101) or {}).get('collect_count')}")
            auto_hive2 = build_preview(ctx, {"id": "farm.hive.auto", "params": {}})
            check("收完之后自动口径不再排它（不会对同一只反复发）",
                  (not auto_hive2.sendable)
                  and any("满箱" in p for p in auto_hive2.problems),
                  str(auto_hive2.problems))

            # 20046 实测（2026-10-29）：箱里有蜜，服务端仍可能说「还不能收获」。
            # 自动通道必须记住这一拒，别拿同一个数值每轮白跑。
            ctx.store.update_row("farm_terrain", {"kind": fte.KIND_HIVE, "id": 9101},
                                 {"collect_count": 100}, endpoint="selftest",
                                 note="蜂箱自检：把蜜量还原成满箱再试")

            def fake_hive_refuse(path, body, *, timeout=15, use_proxy=False):
                return 200, json.dumps({"result": 20046, "error_msg": "蜂蜜还不能收获",
                                        "messages": []}, ensure_ascii=False)

            retry = build_preview(ctx, {"id": "farm.hive.auto", "params": {}})
            check("还原满箱后：自动口径又排上了（说明冷却只看数值，不看「收过」）",
                  retry.sendable and len(retry.requests) == 1, str(retry.problems))
            real_refresh = fte.REFRESH
            fte.TRANSPORT = fake_hive_refuse
            # 被拒后 `run()` 会刷一次最新全景 —— 自检里换成垫片，绝不真发包；
            # 刷完蜜量一样 → 不重发，只退避。
            fte.REFRESH = lambda *_a: [{"id": 9101, "item_id": 107001,
                                       "collect_count": 100, "bee_count": 3}]
            try:
                refused = execute(retry, ctx, sink=lambda _t: None)
                after_refuse = build_preview(ctx, {"id": "farm.hive.auto", "params": {}})
            finally:
                fte.TRANSPORT = real_terrain
                fte.REFRESH = real_refresh
            check("服务端回 20046 → 如实报「蜂蜜还不能收获」（不吞成 success）",
                  (not refused.ok) and "20046" in refused.summary()
                  and "还不能收获" in refused.summary(), refused.summary()[:120])
            check("被 20046 拒过 → 自动口径立刻不再排它（同数值不重复白跑）",
                  (not after_refuse.sendable)
                  and any("满箱" in p for p in after_refuse.problems),
                  str(after_refuse.problems))
            no_bush = _orc("farm.orchard.clean", "bush:9003")
            check("砍过的丛再点 → 报「当前快照里找不到」（不拿旧行再发一条）",
                  not no_bush.sendable and any("找不到" in p for p in no_bush.problems),
                  str(no_bush.problems))
        finally:
            checkin_mod.STATE_PATH_OVERRIDE = real_state_path
            checkin_mod.TRANSPORT = real_transport
            ctx.token = real_token

        # ---- 2026-10-31 用户口径：订单需求写**物品名称**；火车「一节一行」装货 / 领奖 ----
        _orows = ops_rows(ctx)["order_rows"]
        check("逐单行：需求写物品名称（不再是 204043×1 这种裸 ID）",
              bool(_orows)
              and all(not re.search(r"\b\d{6}×", str(row.get("hint") or ""))
                      for row in _orows)
              and any("需求" in str(row.get("hint") or "") for row in _orows),
              str([row.get("hint") for row in _orows][:2]))
        check("逐单行：不再有「本轮排单说明」那种没有按钮的说明行",
              all(str(row.get("key") or "") != "order-plan-notes" for row in _orows)
              and not any("本轮排单说明" in str(row.get("caption") or "") for row in _orows),
              str([row.get("key") for row in _orows]))

        class _TrainStore:
            """只回答 `_train_snapshot` 需要的三个问题（不碰真库、不发包）。"""

            def __init__(self) -> None:
                self.writes: list = []
                self._tables = {
                    "farm_train": [
                        {"train_item_id": 700301, "train_status": 0, "is_unlock": 1,
                         "unlock_level": 0, "box_count": 3},
                        {"train_item_id": 700302, "train_status": 1, "is_unlock": 1,
                         "unlock_level": 0, "box_count": 1},
                    ],
                    "farm_train_box": [
                        {"train_item_id": 700301, "slot": 1, "item_id": 201001, "count": 2,
                         "box_status": 0, "coin": 30, "exp": 40},
                        {"train_item_id": 700301, "slot": 2, "item_id": 201001, "count": 9,
                         "box_status": 0, "coin": 30, "exp": 40},
                        {"train_item_id": 700301, "slot": 3, "item_id": 204105, "count": 1,
                         "box_status": 2, "coin": 50, "exp": 60},
                        {"train_item_id": 700302, "slot": 1, "item_id": 201001, "count": 3,
                         "box_status": 0, "coin": 70, "exp": 80},
                    ],
                    "farm_warehouse_item": [
                        {"category": 1, "item_id": 201001, "count": 5}],
                }

            def table_rows(self, table, *_a, **_k):
                return [dict(row) for row in self._tables.get(table, [])]

            def scalars(self, *_a, **_k):
                return {"train": {"farm_id": "SELFTEST-FARM"}}

            def current_snapshot(self, *_a, **_k):
                return {"id": 1, "farm_id": "SELFTEST-FARM"}

            def update_row(self, table, key, changes, **_k):
                self.writes.append((table, dict(key), dict(changes)))
                return 1

        tctx = Context(store=_TrainStore(), rows=[], base_ms=int(time.time() * 1000),
                       origin="selftest", db_path=Path(":memory:"))
        tgroups = train_rows(tctx)["groups"]
        check("火车逐车厢：一列车一块（不是一张大表）",
              len(tgroups) == 2
              and tgroups[0]["title"].startswith("列车 700301")
              and "未装满" in tgroups[0]["title"],
              str([g["title"] for g in tgroups]))
        trows = {row["key"]: row for g in tgroups for row in g["rows"]}
        check("火车逐车厢：一节一行（4 节 4 行），行里写着要什么 + 库存/还差",
              len(trows) == 4
              and "库存 5" in trows["train-700301-box-1"]["hint"]
              and "还差 4" in trows["train-700301-box-2"]["hint"],
              str([(k, v["hint"]) for k, v in list(trows.items())[:2]]))
        _b1 = trows["train-700301-box-1"]["buttons"]
        _b2 = trows["train-700301-box-2"]["buttons"]
        _b3 = trows["train-700301-box-3"]["buttons"]
        check("火车逐车厢：库存够 → 装货可点；缺货 → 装货置灰（tip 说明还差几件）",
              _b1 and _b1[0]["label"] == "装货" and _b1[0]["enabled"]
              and _b2 and _b2[0]["label"] == "装货" and not _b2[0]["enabled"]
              and "还差 4" in _b2[0]["tip"],
              str((_b1, _b2)))
        check("火车逐车厢：可领奖那节给「领取奖励」（单节一条 collect）",
              _b3 and _b3[0]["label"] == "领取奖励"
              and _b3[0]["action"]["id"] == "farm.train.collect"
              and _b3[0]["action"]["params"].get("slot") == "3",
              str(_b3))
        _b4 = trows["train-700302-box-1"]["buttons"]
        check("火车逐车厢：列车已发车 → 装货置灰并说明「装了也没用」",
              _b4 and not _b4[0]["enabled"] and "装了也没用" in _b4[0]["tip"],
              str(_b4))

        load_prev = _prepare_train_load(
            {"id": "farm.train.load",
             "params": {"train_item_id": "700301", "slot": "1"}}, tctx)
        check("装货预演：可发，body 带 containerized_farm_id / slot / rainbow_coin=0",
              load_prev.sendable
              and "containerized_farm_id=SELFTEST-FARM" in load_prev.requests[0]["body"]
              and "slot=1" in load_prev.requests[0]["body"]
              and "rainbow_coin=0" in load_prev.requests[0]["body"]
              and "train_item_id=700301" in load_prev.requests[0]["body"],
              load_prev.requests[0]["body"] if load_prev.requests else str(load_prev.problems))
        bad_load = _prepare_train_load(
            {"id": "farm.train.load",
             "params": {"train_item_id": "700301", "slot": "2"}}, tctx)
        check("装货预演：缺货在本地就拦下（不发注定 20121 的请求）",
              not bad_load.sendable and any("还差 4" in p for p in bad_load.problems),
              str(bad_load.problems))
        coll_prev = _prepare_train_collect(
            {"id": "farm.train.collect",
             "params": {"train_item_id": "700301", "slot": "3"}}, tctx)
        check("领奖预演：slots 拼成「列车:车厢」（客户端同款格式）",
              coll_prev.sendable and "slots=700301%3A3" in coll_prev.requests[0]["body"]
              or (coll_prev.sendable and "slots=700301:3" in coll_prev.requests[0]["body"]),
              coll_prev.requests[0]["body"] if coll_prev.requests else str(coll_prev.problems))
        bad_coll = _prepare_train_collect(
            {"id": "farm.train.collect",
             "params": {"train_item_id": "700301", "slot": "1"}}, tctx)
        check("领奖预演：不是「可领奖」的车厢一条都不发",
              not bad_coll.sendable and any("不是「可领奖」" in p for p in bad_coll.problems),
              str(bad_coll.problems))

        real_load, real_collect = ftr.load_once, ftr.collect_once
        try:
            ftr.load_once = lambda *a, **k: {"status": "success", "message": "装箱成功"}
            lout = _run_train_load(load_prev, tctx)
            check("装货执行：1 条写请求 + 把这一节回写成「已装箱」",
                  lout.ok and lout.sent == 1
                  and tctx.store.writes
                  and tctx.store.writes[-1][2].get("box_status") == 1,
                  str(tctx.store.writes[-1:]))
            ftr.collect_once = lambda *a, **k: {
                "status": "success", "message": "领取成功",
                "items": [{"item_id": 201001, "count": 2}],
                "trains": [{"train_item_id": 700301, "boxes": [
                    {"slot": 3, "item_id": 204105, "count": 1, "box_status": 0,
                     "coin": 0, "exp": 0}]}]}
            cout = _run_train_collect(coll_prev, tctx)
            check("领奖执行：按回执（msg_type=127）把车厢状态回写进库",
                  cout.ok and cout.sent == 1
                  and any(str(key.get("slot")) == "3" and changes.get("box_status") == 0
                          for _t, key, changes in tctx.store.writes),
                  str(tctx.store.writes[-1:]))
        finally:
            ftr.load_once, ftr.collect_once = real_load, real_collect
        tctx.close()

        # ---- 2026-10-31 用户口径：鱼饵垂钓页要**手动收获**（不只整轮）----
        check("「收获已完工」动作三处都登记了（注册表 / 预演 / 执行）",
              "farm.fishery.harvest" in ACTIONS_BY_ID
              and "farm.fishery.harvest" in _PREPARERS
              and "farm.fishery.harvest" in _RUNNERS)
        _hp = _prepare_fishery_harvest({"id": "farm.fishery.harvest", "params": {}}, ctx)
        check("手动收获预演：要么给出每座厂一条 factory/harvest，要么说明为什么没得收",
              (_hp.sendable
               and all("product_ids=" in r["body"] and "rainbow_coin=0" in r["body"]
                       for r in _hp.requests))
              or bool(_hp.problems),
              f"sendable={_hp.sendable} / {(_hp.problems or _hp.lines)[:1]}")

        class _FishHouse:
            """只回答 runner 需要的三件事：id / ready / products。"""

            def __init__(self, fid: int, ready_ids: list[int]) -> None:
                self.id = fid
                self.ready = [{"product_id": pid, "item_id": 207001} for pid in ready_ids]
                self.products = []
                self.capacity = 1

        _fish_house = _FishHouse(9219563271, [15825653959])
        _bait_house = _FishHouse(9219563272, [15826056297])
        _real_fishery, _real_bait, _real_sendharvest = (ffi.fishery, ffi.bait_factory,
                                                        ffi.send_harvest)
        try:
            ffi.fishery = lambda *a, **k: _fish_house
            ffi.bait_factory = lambda *a, **k: _bait_house
            ffi.send_harvest = lambda _store, house, *_a, **_k: {
                "status": "ok", "src": "server", "message": "已收",
                "product_ids": [one["product_id"] for one in house.ready]}
            _hprev = Preview(action={"id": "farm.fishery.harvest", "params": {}}, targets={
                "mode": "fishery_harvest",
                "houses": [{"kind": "fishery", "id": 9219563271},
                           {"kind": "bait", "id": 9219563272}]})
            _hout = _run_fishery_harvest(_hprev, ctx)
            check("手动收获执行：两座厂各一条（渔场 + 鱼饵厂），合计 2 条请求",
                  _hout.ok and _hout.sent == 2 and len(_hout.reports) == 2,
                  f"ok={_hout.ok} sent={_hout.sent} lines={_hout.lines}")
            # 服务端拒一条 → 停下，不硬打第二座
            ffi.send_harvest = lambda _store, house, *_a, **_k: {
                "status": "error", "src": "server", "message": "未被受理（result=20046）",
                "product_ids": []}
            _hbad = _run_fishery_harvest(_hprev, ctx)
            check("手动收获执行：第一条被拒就停（不连着发第二座）",
                  (not _hbad.ok) and _hbad.sent == 1 and _hbad.errors,
                  f"sent={_hbad.sent} errors={_hbad.errors[:1]}")
            # 没得收（两座都没 ready）→ 一条都不发，也不算失败
            ffi.fishery = lambda *a, **k: _FishHouse(9219563271, [])
            ffi.bait_factory = lambda *a, **k: _FishHouse(9219563272, [])
            _hnone = _run_fishery_harvest(_hprev, ctx)
            check("手动收获执行：两座都没完工 → 0 条请求、不报错",
                  (not _hnone.sent) and not _hnone.errors,
                  f"sent={_hnone.sent} lines={_hnone.lines}")
        finally:
            ffi.fishery, ffi.bait_factory, ffi.send_harvest = (
                _real_fishery, _real_bait, _real_sendharvest)

        ctx.close()
        check("操作层不 import Qt（CLI / 后台线程可直接用，不依赖界面）",
              ("import " + "PySide6") not in src_text
              and ("from " + "PySide6") not in src_text)
    finally:
        OUT_DIR = real_out_dir           # 把落盘目录还原（自检不许留下副作用）
        unlink_tree(tmp)

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 源文件 {Path(source).name}")
    for line in failures:
        print("  ✗ " + line)
    return 1 if failures else 0


def store_rows(ctx: Context, table: str, *, where: dict | None = None) -> list[dict]:
    """小工具：重新读一遍业务表（确认回写真的落库了，而不是只看缓存）。"""
    if ctx.store is None:
        return []
    return ctx.store.table_rows(table, where=where) if where else ctx.store.table_rows(table)


if __name__ == "__main__":
    raise SystemExit(main())
