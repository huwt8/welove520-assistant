#!/usr/bin/env python3
"""任务通道（lane）：**一件事一条线程**，互不堵车。

为什么要这个模块
----------------
2026-10-17 之前的自动化是「一个心跳 + 串行 if」：`on_tick()` 每 5 秒依次问
「该收农田吗 / 该跑订单吗 / 该喂吗 / 该收工厂吗」，任一通道在发包（`self._acting`）
就把**其它所有通道一起挡掉**。于是：

* 收工厂要发 5 条请求（几秒），这期间农田熟了也收不了，只能等下一轮；
* 「库存监控」里的**自动生产 / 自动出售**根本没有调度入口 —— 逐物品开了开关，
  也只有人手动点「补货一轮 / 按出售超上限」才动一下，看起来「完全是无效的状态」。

本模块把「该不该跑」和「怎么跑」分开：

* `Board` —— **每通道的运行态**（上一轮时刻 / 今日轮数 / 连续失败 / 退避 / 是否在跑），
  纯内存、纯逻辑、可注入时钟，自检直接测它；
* `LANES` —— 通道清单（key / 中文名 / 走的动作 id / 默认节奏 / 每日上限 / 退避）；
* `run_round()` —— 一条通道跑一轮：**在调用线程里**自己开库、自己建预演、自己发包、
  自己回写。因为它每条通道一个线程，所以「各开一条 SQLite 连接」是必须的
  （WAL + busy_timeout 已就位，跨连接读写互不阻塞）。

纪律
----
* **一条通道同时只跑一轮**（`busy`），但**不同通道并发**（上限见 `MAX_PARALLEL`）；
* 失败**退避**：`backoff_ms × 2^(连续失败-1)`，封顶 `MAX_BACKOFF_MS`；
* 「没事可做」不算失败（预演不可发 → `skipped`），不累计连击、不进退避；
* 所有节奏都带抖动（`spread`），不做整点发包。
"""

from __future__ import annotations

import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

#: 同时最多几条通道在跑。游戏接口对并发很敏感（签名/ts 各自独立，但服务端有频控），
#: 3 条足够让「收工厂」不再挡住「收农田」，又不会一次打一堆请求过去。
MAX_PARALLEL = 3

#: 失败退避的基数与上限（与农田自动收获的历史纪律一致）
DEFAULT_BACKOFF_MS = 120_000
MAX_BACKOFF_MS = 10 * 60_000

#: 会「抢厂位/抢地块」的那几条通道属于同一互斥组：它们都从同一份快照算「还有空位」，
#: 同时跑必然有一方被服务端拒（20003 / 20006），退避反而让自动化停更久。
GROUP_PRODUCE = "produce"


# ============================================================================
# 条件探针：心跳每拍问一句「判定条件满足了没」
# ============================================================================
# 2026-10-19 用户提问：「为什么是数据变了立刻执行，不是满足判定条件立刻执行？」
# —— 因为他看到的界面文案（以及旧实现）确实是「数据变没变」驱动的：本地库的
# `mtime` 一变就重算一轮，没变就等到点或兜底。这在语义上是**唤醒机制**，不是
# **执行条件**，但两件事混在一句文案里，读起来就是「数据不变就不动」。
#
# 现在把它们彻底分开：
#
# * **执行条件**（`Probe`）—— 每拍（2 秒）直接读本地库判一次「现在有没有事要做」，
#   与数据变没变**完全无关**。作物熟了 / 工厂出锅 / 库存超上限，条件一为真立刻起一轮；
# * **唤醒机制**（`src_sig`）—— 只是「便宜地跳过无意义的完整预演」的优化，
#   条件不满足时用它省 CPU；条件满足时它完全不参与判断。
#
# 探针必须是**只读、0 发包、毫秒级**（本机实测：scan 三表 0.7ms / plan_fill 3.4ms /
# plan_sales 0.4ms，七条全跑 < 5ms，占心跳 2 秒的 0.25%）。

PROBE_READY = "ready"      # 条件已满足 → 立刻起一轮（不等数据变化、不等到点）
PROBE_IDLE = "idle"        # 条件还不满足 → 交给到点/兜底复算，不做完整预演
PROBE_DONE = "done"        # **今天这件事已经办完**（打卡已打）→ 连判定都不做
PROBE_UNKNOWN = "unknown"  # 探针自己算不出（库还没开等）→ 退回原逻辑


@dataclass(frozen=True)
class Probe:
    """一次**廉价条件检查**的结论。

    `why` 是给人看的一句话，会直接写进状态行 —— 用户问「为什么不动」时，
    这里必须能回答「因为条件还不满足：没有成熟地块」，而不是「数据没变」。
    """

    state: str = PROBE_UNKNOWN
    why: str = ""

    @property
    def ready(self) -> bool:
        return self.state == PROBE_READY

    @property
    def done(self) -> bool:
        return self.state == PROBE_DONE


def ready(why: str = "") -> Probe:
    return Probe(PROBE_READY, why)


def idle(why: str = "") -> Probe:
    return Probe(PROBE_IDLE, why)


def done(why: str = "") -> Probe:
    return Probe(PROBE_DONE, why)


@dataclass(frozen=True)
class LaneSpec:
    """一条通道的静态定义（节奏、上限、动作）。

    ⚠ 2026-10-19 起 `interval_ms` 的语义变了：**它不再是「轮次间隔」，而是
    「上一轮真发了包之后，下一轮至少要隔多久」**。

    为什么：要不要动手**完全是本地判断**（读本地库 → 算计划 → 没有待办就跳过），
    本地判断一步网络都不发，没必要按时间排队。真正需要节奏的只有「发包」那一下：

    * 本地判定（0 发包）→ **数据一变就立刻再判**，平时数据没变就等到点/兜底复算；
    * 真发过包的轮 → 按 `interval_ms` 隔开（服务端礼貌 + 防同一件事重复发）。

    `recheck_ms` 是「数据一点没变时，多久兜底复算一次」——时间会改变状态
    （作物成熟、工厂完工、动物饿了），本地不重新算一遍就会漏。它只读库、不发包。
    """

    key: str
    label: str
    action_id: str
    page: str
    interval_ms: int
    spread: float = 0.2
    #: 每日发包轮数上限（兜底，防「像脚本」）。**0 = 不限**：一直跑
    #: （2026-10-30 订单通道改此口径——上限只是兜底不是目标，真正的节奏
    #: 约束是 `interval_ms` 与探针判定「没事可做就不发包」）。
    max_per_day: int = 300
    backoff_ms: int = DEFAULT_BACKOFF_MS
    #: 数据没变时的兜底复算间隔（纯本地、不发包）。到点/数据变化都会提前唤醒。
    recheck_ms: int = 90_000
    #: 互斥组：**同组的通道不许同时跑**（空 = 不参与互斥）。
    #: 为什么需要：`restock` / `orders` / `feed` 三条都会「排产 + 种地」，
    #: 各开一条连接、各读一份快照，同时跑就会各自认为「厂里还有空位」→ 两边都发，
    #: 后到的吃 `20003 生产栏位已满，请等待、加速或购买新的栏位！`
    #: （2026-10-18 12:38 真库实测：补货排产 鸡饲料/红糖 两条全被拒）。
    group: str = ""
    #: **判定条件**的人话描述（写到界面「它为什么现在要动」那一行）。
    trigger: str = ""
    #: 条件探针说「已满足」时，两轮发包之间的**最小防抖**（毫秒）。
    #: 比 `interval_ms` 小得多：条件驱动的通道一轮就把能做的做完，条件自然变假；
    #: 这里只防「回写慢半拍 → 同一件事连发两次」。
    min_gap_ms: int = 8_000
    #: **纯时间驱动**：完全忽略数据指纹，只认探针说的「到点了吗」。
    #:
    #: 为什么需要（2026-10-19，鸟巢）：这条通道每跑一轮都会写
    #: `checkin_state.json`（记 checked_at / 新 nestList），而那个文件是
    #: `source_signature()` 的一段 —— 指纹必然变化。按默认逻辑「数据变了就重算」，
    #: 它会在下一拍（2 秒后）再跑一轮，然后再写、再变……变成每 2 秒一轮的死循环。
    #: 所以这类通道必须**只认时间**：探针说没到点就不许跑，数据怎么变都不许。
    time_driven: bool = False

    def gap_ms(self, rng: random.Random | None = None) -> int:
        """本轮间隔（带 ±spread 抖动）。"""
        roller = rng or random
        return max(1_000, int(self.interval_ms
                              * roller.uniform(1 - self.spread, 1 + self.spread)))


#: 全部通道。**顺序即「谁先拿到并发名额」**：纯收益的排前面，花钱的排后面。
#:
#: `trigger` 是**执行条件**（不是「数据变了」）：心跳每 2 秒用廉价探针判一次，
#: 条件一为真立刻起一轮；条件不满足时连完整预演都不做。
LANES: tuple[LaneSpec, ...] = (
    # 2026-10-19：打卡走的是**小程序链路**（mp/tree），与农场库完全无关；
    # 一天只该真发一次，所以 `max_per_day=2`（首次 + 一次失败重试），
    # 打完由探针直接说「今天已经想过」→ **连判定都不做**（0 发包、0 预演）。
    LaneSpec("checkin", "每日想你（打卡）", "checkin.daily", "checkin",
             interval_ms=60_000, spread=0.1, max_per_day=2, recheck_ms=6 * 3600_000,
             trigger="今天还没「想你」（当天已打过 → 直接不再判定）"),
    # 农场宝箱（2026-11-19 新增）：**只开免费箱**，收费的一条都不发。
    # 探针读 `checkin_state.json` 的 `farm_giftbox.box`（每次「⟳ 获取最新数据」/
    # 事件采集都会 `sync_snapshot` 刷新它，所以场上有没有箱子是**本地就能判**的）：
    # `present and free` → 立刻开；否则按 `box_at` 算兜底复查时刻。
    # 为什么必须 `time_driven`：一轮会写 `checkin_state.json`，指纹必变，
    # 条件驱动会退化成每 2 秒一轮。
    # 不分组：开箱不排产、不种地、不装车，与工厂/农田没有资源冲突。
    # 每日 24 轮只是兜底（真箱子一天刷一个，探测到就开，开完探针自己转 idle）。
    LaneSpec("giftbox", "农场宝箱（只开免费的）", "farm.giftbox", "checkin",
             interval_ms=60 * 60_000, spread=0.05, max_per_day=24,
             recheck_ms=60 * 60_000, time_driven=True, min_gap_ms=60_000,
             trigger="场上有免费宝箱（`msg_type=2.gift_box` 且 `cost_rainbow_coin=0`）；"
                     "要花彩虹币的箱子一律不碰，只在兜底周期复查一次"),
    # 广告奖励（2026-11-19 新增）：随机奖励 + 体力两类，**有次数才领，20150 立即停**。
    # 探针读 `farm_ad.lefts_now`（同样由取数时的 `sync_snapshot` 刷新）：
    # 两类任一 > 0 → 跑一轮；都是 0 → 按 `lefts_at` 算兜底复查（次数每天重置）。
    # ⚠ 服务端不校验 `play_id`，这是「跳过广告直接领」—— 次数与奖励仍在服务端留痕，
    #   所以**默认关闭**（`ui_prefs.DEFAULTS["auto_ad"] = False`），要用户自己点开。
    LaneSpec("ad", "广告奖励（随机奖励 / 体力）", "farm.ad", "checkin",
             interval_ms=30 * 60_000, spread=0.05, max_per_day=12,
             recheck_ms=30 * 60_000, time_driven=True, min_gap_ms=60_000,
             trigger="还有可领的次数（`ad_video_left_count` / "
                     "`ad_obtain_accelerate_energy_count` > 0）；两类都是 0 就只复查不领"),
    LaneSpec("factory", "工厂自动收成品", "factory.harvest", "factories",
             interval_ms=90_000, spread=0.2, max_per_day=400,
             trigger="有工厂的锅已经完工（本地按开工时刻算，不看数据变没变）"),
    LaneSpec("harvest", "农田自动收获", "harvest.item", "fields",
             interval_ms=20_000, spread=0.2, max_per_day=300,
             trigger="有地块的作物已经成熟（本地按种植时刻算，不看数据变没变）"),
    # 蜂箱（2026-10-29 新增）：花蜜由蜜蜂从花丛搬进蜂箱攒成蜂糖，`beehive/harvest` 收。
    # **条件驱动**（本地读库判箱内蜜量，0 发包），不是时间驱动。
    # 为什么自动口径是「满箱」而手动是「有蜜就收」：蜂糖 16 小时一份，有蜜就收等于把
    # 一份拆成几十条请求（收益不变、请求翻倍）；想马上拿的人点手动按钮就行。
    # 蜂箱**没有** `produce_start_time` / `left_time`，排不出到期时刻，只能按蜜量判。
    LaneSpec("hive", "蜂箱自动收蜂糖", "farm.hive.auto", "orchard",
             interval_ms=10 * 60_000, spread=0.1, max_per_day=48,
             trigger="蜂箱满箱（箱内蜜 ≥100）或有蜜且箱里没蜜蜂"
                     "（本地按箱内蜜量判，不看数据变没变；蜂箱没有产出锚点，排不出到期时刻）"),
    # 鱼饵垂钓（2026-10-29 新增）：诱饵 206001~3 在鱼饵厂排产、海鲜 207001~3 靠
    # `fishery/fish` 钓。**条件驱动**：周期状态就在全景 `msg_type=104`
    # （`left_time` / `fish_count`），本地 0 发包就能判「现在能不能钓」。
    # 与补货/订单/养殖同组：这一轮会在鱼饵厂排产，同组互斥才不会两边各排一锅。
    LaneSpec("fishery", "鱼饵垂钓（诱饵排产 + 垂钓 + 收）", "farm.fishery.auto", "fishery",
             interval_ms=10 * 60_000, spread=0.1, max_per_day=48, group=GROUP_PRODUCE,
             recheck_ms=5 * 60_000,
             trigger="周期可钓（`left_time<=0` 且本周期没钓满 2 次）且海鲜低于下限、诱饵够；"
                     "或诱饵低于下限且鱼饵厂有空位（本地读 msg_type=104 + 库存，0 发包）"),
    # 订单**排在同组最前**（2026-10-25 调序）：它和 feed/restock/train 同属
    # `GROUP_PRODUCE`，同一时刻只许一条跑。日志实测「订单等补货跑完」368 次、
    # 「并发已满 3/3」362 次 —— 订单永远排在后面就永远拿不到名额。
    # 订单是有时效的（会过期）且直接换金币，比补货/喂养更该先跑；
    # 补货/喂养错过一轮只是晚几分钟，订单错过一轮可能就是白丢一单。
    # **不设每日上限**（2026-10-30 用户拍板「自动化订单也不设定上限，一直跑」）：
    # `max_per_day=0` 表示不限 —— 以前 200 轮在订单密集时就是 ≈600 单/天封顶，
    # 到了就静悄悄停（docs §83 修过一次界面/LANES 口径不一，这次干脆去掉兜底）。
    LaneSpec("orders", "订单自动跑一轮", "order.auto", "orders",
             interval_ms=600_000, spread=0.15, max_per_day=0, group=GROUP_PRODUCE,
             trigger="订单板上有能提交的单 / 待领奖的单 / 按规则该删的单"),
    LaneSpec("feed", "养殖自动喂养", "animal.auto", "yards",
             interval_ms=90_000, spread=0.2, max_per_day=300, group=GROUP_PRODUCE,
             trigger="有动物空闲可喂 / 有产物待收（空闲就直接喂；饲料不够才排产，一锅 3 份）"),
    LaneSpec("restock", "库存自动补货", "warehouse.restock", "warehouses",
             interval_ms=120_000, spread=0.25, max_per_day=200, group=GROUP_PRODUCE,
             trigger="页面上显示待补货，且还有空闲厂位或空地（与「能生产就生产」同一份计划；"
                     "不含饲料厂 —— 饲料归养殖页）"),
    LaneSpec("sell", "库存自动出售", "warehouse.sell", "warehouses",
             interval_ms=300_000, spread=0.25, max_per_day=100,
             trigger="有物品现有量 > 上限，且那一行开了「自动出售」"),
    # 鸟巢：**纯时间驱动**（每 30 分钟一轮）。为什么不能条件驱动：
    # 存量只存在于服务端，本地那份 `farm_nest` 是上一轮的快照，判不出「现在有几件」；
    # 而且每跑一轮都会写 checkin_state.json → 指纹必变，条件驱动会退化成每 2 秒一轮。
    LaneSpec("nest", "鸟巢自动刷新（收有存量的巢）", "farm.nest", "nest",
             interval_ms=30 * 60_000, spread=0.02, max_per_day=50,
             recheck_ms=30 * 60_000, time_driven=True,
             trigger="距上次刷新满 30 分钟（时间驱动：不看数据指纹，"
                     "否则一轮写一次状态文件就会自己触发自己）"),
    # 市场：**纯时间驱动**，但节奏不是我们定的 —— 是**服务端给的刷新点**
    # （`market/query` 的 `next_refresh_time`，实测 23:00 整；买完再查这个值不变）。
    # 所以探针只看「本地记的刷新点到了没」，到点才发 query；一轮写一次状态文件
    # → 必须 time_driven，否则「指纹变了」会把它退化成每 2 秒一轮。
    LaneSpec("market", "市场刷新后按名单自动买", "farm.market", "market",
             interval_ms=60 * 60_000, spread=0.02, max_per_day=24,
             recheck_ms=10 * 60_000, time_driven=True,
             trigger="到了服务端给的 next_refresh_time（不是固定间隔；"
                     "刷新点由 market/query 返回，一次刷新只买一轮）"),
    # 小动物找物品：**纯时间驱动**（每 10 分钟扫一轮）。为什么不能条件驱动：
    # 订单「到场」是服务端按绝对时刻推的，本地只有上一轮快照；而且一轮会写
    # checkin_state.json → 指纹必变，条件驱动会退化成每 2 秒一轮。
    # 到场的单不多，10 分钟一轮足够及时（appear_left_time 精度是分钟级）。
    LaneSpec("npc", "小动物订单按名单完成 / 取消", "farm.npc", "npc",
             interval_ms=10 * 60_000, spread=0.05, max_per_day=72,
             recheck_ms=10 * 60_000, time_driven=True,
             trigger="每 10 分钟扫一轮（时间驱动：订单到场由服务端按绝对时刻推，"
                     "本地判不出；一轮写一次状态文件，条件驱动会自己触发自己）"),
    # 火车：**纯时间驱动**（每 10 分钟一轮）。为什么不能条件驱动：
    # 车厢「装满了没 / 发车回来没」是服务端按时间推的，本地只有上一轮快照；
    # 而且一轮会写 checkin_state.json → 指纹必变，条件驱动会退化成每 2 秒一轮。
    # 与补货/订单/养殖同组：这一轮会排产（工厂一锅/地块一批），同组互斥防抢厂位。
    # 火车：**条件优先 + 10 分钟兜底**（2026-10-25 改）。原来纯时间驱动「满 10 分钟才跑」，
    # 导致页面上一眼看得见的「2 节可领奖」要白等最多 10 分钟。现在探针先看本地那份
    # `farm_train`：有可领奖的车厢（纯收益）或货够可装的车厢 → 立刻跑；
    # 都没有才等 10 分钟兜底（发车/返程/新需求这些本地判不出）。
    # `time_driven` 仍然保留：它管的是「探针说没事时别被数据指纹放行」——
    # 这条通道每跑一轮都写 checkin_state.json，不设这道闸就会自己触发自己。
    # 与补货/订单/养殖同组：这一轮会排产（工厂一锅/地块一批），同组互斥防抢厂位。
    LaneSpec("train", "火车车厢（领奖 / 装箱 / 缺货排产）", "farm.train", "train",
             interval_ms=10 * 60_000, spread=0.05, max_per_day=72,
             recheck_ms=10 * 60_000, time_driven=True, group=GROUP_PRODUCE,
             trigger="有可领奖的车厢 / 货够可装的车厢（条件满足立刻跑）；"
                     "都没有就每 10 分钟兜底看一眼（发车、返程、换需求由服务端推）"),
    # 熊猫侦探社：**纯时间驱动**（每 10 分钟看一眼「醒了没」）。为什么不能条件驱动：
    # 睡觉剩余（买完 2 小时）与结果过期（3 小时）都是服务端按绝对时刻推的，本地只有
    # 上一轮快照；而且一轮写一次 checkin_state.json → 指纹必变，会自我触发成死循环。
    # 每日上限 12：一次买完要睡 2 小时，一天最多也就 12 轮。
    LaneSpec("panda", "熊猫侦探社（找物 / 买数量最多那档）", "farm.panda", "panda",
             interval_ms=10 * 60_000, spread=0.05, max_per_day=12,
             recheck_ms=10 * 60_000, time_driven=True,
             trigger="每 10 分钟看一次（时间驱动：睡觉剩余 / 结果过期由服务端按绝对时刻推；"
                     "一轮写一次状态文件，条件驱动会自己触发自己）"),
    # 神秘商店（2026-10-31 新增）：**纯时间驱动** —— 每天 **20:00** 刷新一次。
    # 为什么不能条件驱动：商品内容只存在于服务端，本地那份是上一轮快照，判不出
    # 「现在刷新了新货」；而且一轮会写 checkin_state.json → 指纹必变，
    # 条件驱动会退化成每 2 秒一轮。20:00 之后由探针看「上次查询早于今天的刷新点」
    # 才跑一轮；跑完当天不再动。
    # 与补货/订单等**不同组**：兑换不占厂位、不种地，只花彩券/水晶。
    LaneSpec("secretshop", "神秘商店（刷新后按名单 + 保底兑换）", "farm.secretshop",
             "secretshop", interval_ms=60 * 60_000, spread=0.02, max_per_day=6,
             recheck_ms=20 * 60_000, time_driven=True,
             trigger="过了每天的 20:00 刷新点、且今天还没查过（时间驱动："
                     "商品只在服务端刷新，本地判不出；一轮写一次状态文件，"
                     "条件驱动会自己触发自己）"),
)

LANE_BY_KEY: dict[str, LaneSpec] = {spec.key: spec for spec in LANES}


@dataclass
class LaneState:
    """一条通道的**运行态**（只活在内存里，重启清零；节奏本身不落库）。"""

    spec: LaneSpec
    busy: bool = False
    last_ms: int = 0
    gap_ms: int = 0          # 上一轮发包后抽的间隔，下一轮按它挡
    day: str = ""
    rounds_today: int = 0    # 今日「本地判定」次数（含跳过）
    sends_today: int = 0     # 今日「真发了包」的轮数（每日上限按它算）
    fails: int = 0
    backoff_until: int = 0
    last_text: str = ""
    last_ok: bool = False
    last_requests: int = 0   # 上一轮实际发了几条请求（0 = 纯本地判定/跳过）
    src_sig: str = ""        # 上一轮结束时「本地数据」的指纹（只用来省 CPU，不是执行条件）
    next_due_ms: int = 0     # 本地算出来的「下一个动作到点时刻」（0 = 算不出）
    probe_state: str = ""    # 这一拍条件探针的结论（ready/idle/done/unknown）
    probe_text: str = ""     # 结论的人话（写进状态行，回答「为什么不动」）
    probe_driven: bool = False   # 这一轮是不是「探针说条件满足」触发的
    probe_hold_until: int = 0    # 探针误报后的按住时刻（防「误报 → 每 8 秒空转一轮」）
    runs: int = 0
    skipped: int = 0
    oks: int = 0

    # ---- 展示 ----
    def describe(self, now_ms: int | None = None) -> str:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        bits = []
        if self.busy:
            bits.append("⏳ 正在跑")
        elif self.backoff_until > now:
            bits.append(f"⏸ 退避 {(self.backoff_until - now) / 1000:.0f}s")
        elif self.last_ms:
            bits.append(f"{fmt_ago(now - self.last_ms)}前")
        else:
            bits.append("还没跑过")
        if self.probe_text:
            mark = {PROBE_READY: "● 条件已满足", PROBE_IDLE: "○ 条件未满足",
                    PROBE_DONE: "✔ 今天已办完"}.get(self.probe_state, "· 条件")
            bits.append(f"{mark}：{self.probe_text}")
        bits.append(f"今日 判定 {self.rounds_today} 次 · 发包 {self.sends_today} 轮")
        if self.last_text:
            bits.append(("✔ " if self.last_ok else "· ") + self.last_text)
        return " ｜ ".join(bits)


def db_signature(db_path) -> str:
    """本地库「变没变」的廉价指纹（只 stat 文件，不查库、不发包）。

    WAL 模式下真正的写入落在 `-wal` 上，主库文件可能一直不动 —— 所以两个都看。
    `mtime_ns + size` 足够区分「有新数据落库 / 刚回写过」。
    """
    bits = []
    for suffix in ("", "-wal"):
        try:
            stat = Path(str(db_path) + suffix).stat()
            bits.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            bits.append("0")
    return "|".join(bits)



def fmt_ago(milliseconds: int) -> str:
    seconds = max(0, int(milliseconds) // 1000)
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分"
    return f"{seconds // 3600} 时"


class Board:
    """通道调度板：**决定「这条通道现在能不能起一轮」**，并记住运行态。

    只管并发与节奏，不碰网络、不碰数据库 —— 所以可以注入假时钟做自检。
    """

    def __init__(self, specs: tuple[LaneSpec, ...] = LANES,
                 rng: random.Random | None = None, max_parallel: int = MAX_PARALLEL):
        self.states: dict[str, LaneState] = {spec.key: LaneState(spec) for spec in specs}
        self.rng = rng or random.Random()
        self.max_parallel = int(max_parallel)

    # ---- 查 ----
    def state(self, key: str) -> LaneState:
        return self.states[key]

    def busy_keys(self) -> list[str]:
        return [key for key, state in self.states.items() if state.busy]

    def active(self) -> int:
        return len(self.busy_keys())

    def note_probe(self, key: str, probe: Probe | None) -> None:
        """把这一拍的条件探针结论记进运行态 → 界面状态行显示「条件：…」。

        只在**种类变化时**记（ready/idle 互转 + 文案变了），避免 2 秒一次刷新把
        界面刷得停不下来。文案本身就写得很短（「没有成熟地块」）。
        """
        state = self.states.get(key)
        if state is None or probe is None:
            return
        if state.probe_state == probe.state and state.probe_text == probe.why:
            return
        state.probe_state = probe.state
        state.probe_text = probe.why

    def due(self, key: str, *, now_ms: int | None = None,
            enabled: bool = True, src_sig: str = "",
            probe: Probe | None = None) -> tuple[bool, str]:
        """能不能起一轮 → `(可以吗, 原因)`。原因直接拿去写状态行。

        **决定顺序（2026-10-19 改：执行条件与唤醒机制彻底分开）**：

        1. 开关 / 在跑 / 退避 / 每日发包上限 —— 硬性；
        2. **探针说「今天已经办完」**（打卡已打）→ 直接拒绝，**连预演都不做**；
        3. **探针说「条件已满足」→ 立刻放行**，不看数据指纹、不等到点时刻
           （只守 `min_gap_ms` 的防抖，防「回写慢半拍 → 同一件事连发两次」）；
        4. 探针说不满足 → 完整预演没必要跑：本地算到点时刻，或到兜底复算时间再看一眼；
           数据指纹变了也会放行（那是「有新数据，值得重算」，不是执行条件）；
        5. 并发名额 / 同组互斥。
        """
        state = self.states[key]
        spec = state.spec
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        if not enabled:
            return False, f"{spec.label}：开关关着"
        if state.busy:
            return False, f"{spec.label}：上一轮还没跑完"
        if state.backoff_until > now:
            left = (state.backoff_until - now) / 1000
            return False, f"{spec.label}：连续失败 {state.fails} 次，退避 {left:.0f} 秒"
        self._roll_day(state, now)
        if spec.max_per_day > 0 and state.sends_today >= spec.max_per_day:
            return False, f"{spec.label}：今天已发包 {spec.max_per_day} 轮（兜底上限）"
        # ② 今天这件事**已经办完**（打卡已打）：不再判定、不再预演。
        #    用户原话：「打卡是已经想过当天就不再执行判断」。
        if probe is not None and probe.state == PROBE_DONE:
            return False, f"{spec.label}：{probe.why or '今天这件事已经办完了'}"
        ready = probe is not None and probe.state == PROBE_READY
        cond = (probe.why if probe is not None and probe.why else "")
        # 探针误报的按住期：上一轮它说「有事」，预演却说「没事可做」（0 发包）→
        # 不能每 8 秒重复跑一轮完整预演 + 写一行日志。按住一个兜底周期再听它。
        # ⚠ 期间**有新数据进来就作废**：用户在游戏里腾出了厂位、再点一次「获取最新数据」，
        #   上一轮「没事可做」的结论就不成立了，必须立刻重判（否则要白等 90 秒）。
        if ready and state.probe_hold_until > now:
            if state.src_sig and src_sig and src_sig != state.src_sig:
                state.probe_hold_until = 0
            else:
                left = (state.probe_hold_until - now) / 1000
                return False, (f"{spec.label}：条件看起来满足了（{cond}），但上一轮预演说没事可做，"
                               f"先按住 {left:.0f} 秒再看（防止每拍空转）")
        # ③ 只有「真发过包」的轮次才需要节奏；条件已满足时只守最小防抖。
        if state.last_requests > 0 and state.last_ms:
            gap = state.gap_ms or spec.gap_ms(self.rng)
            if ready:
                gap = min(gap, max(1_000, int(spec.min_gap_ms)))
            if now - state.last_ms < gap:
                left = (gap - (now - state.last_ms)) / 1000
                kind = "条件已满足" if ready else f"上一轮发了 {state.last_requests} 条包"
                return False, (f"{spec.label}：{kind}，按服务端礼貌还差 {left:.0f} 秒"
                               + (f"（{cond}）" if ready and cond else ""))
        # ③.5 纯时间驱动的通道：探针说没到点就**到此为止**。
        #     不能再往 ④ 走 —— 那里的「数据指纹变了就放行」对这种通道是毒药：
        #     它自己每跑一轮就写一次 checkin_state.json，指纹必然变，会自我触发成死循环。
        if spec.time_driven and not ready:
            return False, f"{spec.label}：{cond or '还没到点'}"
        # ④ 条件不满足时，没必要跑完整预演：等到点，或者到兜底复算时间。
        #    ⚠ 条件是「已满足」时**完全不看这段** —— 数据没变也照样立刻跑。
        if not ready and src_sig and state.src_sig and src_sig == state.src_sig and state.last_ms:
            # 「到点」只认**这一轮之后**才到的点：如果上次跑的时候这个点就已经过了
            # （说明当时也没办成，比如仓库满），再按它放行就会每 2 秒重算一次 ——
            # 那种情况交给兜底复算，不空转。
            due_hit = bool(state.next_due_ms) and state.last_ms < state.next_due_ms <= now
            if due_hit:
                pass                              # 本地算的到点时刻到了 → 放行
            elif state.next_due_ms > now:
                left = (state.next_due_ms - now) / 1000
                return False, (f"{spec.label}：{cond or '条件还不满足'}；"
                               f"本地算下一个动作在 {fmt_ago(left * 1000)}后到点"
                               "（每 2 秒复查一次，条件一满足立刻跑）")
            elif now - state.last_ms < spec.recheck_ms:
                left = (spec.recheck_ms - (now - state.last_ms)) / 1000
                return False, (f"{spec.label}：{cond or '条件还不满足'}；"
                               f"{left:.0f} 秒后再查一次（每 2 秒判一次，条件一满足立刻跑）")
        if self.active() >= self.max_parallel:
            return False, f"{spec.label}：并发已满（{self.active()}/{self.max_parallel} 条通道在跑）"
        if spec.group:
            for other in self.busy_keys():
                if other != key and self.states[other].spec.group == spec.group:
                    return False, (f"{spec.label}：等「{self.states[other].spec.label}」跑完"
                                   f"（同组都抢同一批厂位/地块，一起跑必有一方被拒）")
        state.probe_driven = ready
        if ready:
            return True, f"{spec.label}：条件已满足 —— {cond or '有事可做'}（立刻跑）"
        return True, f"{spec.label}：可以跑"

    # ---- 改 ----
    def mark_start(self, key: str, *, now_ms: int | None = None) -> int:
        """标记开跑 → 返回本轮间隔（发包后用），并清掉上一轮的发包计数。"""
        state = self.states[key]
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        state.busy = True
        state.last_ms = now
        state.last_requests = 0      # 还没发；跑完由 mark_done 填
        state.runs += 1
        self._roll_day(state, now)
        state.rounds_today += 1
        gap = state.spec.gap_ms(self.rng)
        state.gap_ms = gap
        return gap

    def mark_done(self, key: str, *, ok: bool, text: str = "",
                  now_ms: int | None = None, failed: bool = False,
                  requests: int = 0, next_due_ms: int | None = None,
                  src_sig: str = "") -> None:
        """一轮结束。`ok=True` 清连击；`failed=True` 才累计退避；
        `ok=False, failed=False` = 跳过（没事可做），不改节奏也不退避。

        `requests` = 这一轮**实际发出**几条请求（0 = 纯本地判定）：
        只有 >0 才计入「今日发包轮数」，也才有资格触发 `interval_ms` 的节奏。
        `next_due_ms` = 本地算出的下一个动作到点时刻（0/None = 算不出）。
        `src_sig` = 本轮结束时的数据指纹（下一拍拿它判断「数据变没变」）。
        """
        state = self.states[key]
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        state.busy = False
        state.last_text = text or state.last_text
        state.last_ok = bool(ok)
        state.last_requests = max(0, int(requests or 0))
        if state.last_requests:
            state.sends_today += 1
        if next_due_ms is not None:
            state.next_due_ms = max(0, int(next_due_ms))
        if src_sig:
            state.src_sig = src_sig
        if ok:
            state.fails = 0
            state.backoff_until = 0
            state.oks += 1
        elif failed:
            state.fails += 1
            delay = min(state.spec.backoff_ms * (2 ** (state.fails - 1)), MAX_BACKOFF_MS)
            state.backoff_until = now + delay
        else:
            state.skipped += 1
        # 探针说「有事」、预演却说「没事可做」（0 发包）→ 按住一个兜底周期。
        # 否则每 min_gap_ms（8 秒）就重复跑一次完整预演，还会往流水里写一堆「跳过」。
        if state.probe_driven and state.last_requests == 0:
            state.probe_hold_until = now + state.spec.recheck_ms
        state.probe_driven = False

    # ---- 内部 ----
    @staticmethod
    def _roll_day(state: LaneState, now_ms: int) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(now_ms / 1000))
        if state.day != day:
            state.day = day
            state.rounds_today = 0
            state.sends_today = 0



def _is_locked(exc: BaseException) -> bool:
    """这个异常是「库被别的连接锁着」吗？（换个几百毫秒就能过的那种）"""
    import sqlite3

    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _load_ctx_with_retry(loader, db_path, *, token=None, fv=None, timeout=None,
                         attempts: int = 3):
    """开连接时撞上写锁 → 短重试（0.3s / 0.6s）；**只对锁冲突**，其它异常照旧抛。

    为什么只重试这一步：`load_context` 会 `Store(...)` → `migrate()`，那是**写库**，
    三条通道同时起线程就必然互相抢一次写锁。抢不到属于「等一下就好」，不该让整轮
    判失败再退避 120 秒（250 + 430 次失败里绝大多数是这一种）。
    发包那一段**绝不重试** —— 宁可不做，也不能把同一条写请求发两遍。
    """
    last: BaseException | None = None
    for index in range(max(1, int(attempts))):
        try:
            return loader(db_path, token=token, fv=fv, timeout=timeout)
        except BaseException as exc:      # noqa: BLE001 —— 下面按类型过滤
            if not _is_locked(exc):
                raise
            last = exc
            if index + 1 < attempts:
                time.sleep(0.3 * (index + 1))
    raise last if last is not None else RuntimeError("开库失败")


def run_round(db_path: Path | str, spec: LaneSpec,
              build: Callable[[Any], tuple[Any, str, dict]], *,
              token: str | None = None, fv: str | None = None,
              timeout: float | None = None, sender: Any = None,
              sleep_ms: int = 0) -> dict:
    """**在调用线程里**跑一轮：开自己的库连接 → 建预演 → 执行 → 关连接。

    为什么每条通道自己开连接：SQLite 连接不是线程安全的（本项目的 `Store` 虽然加了锁、
    `check_same_thread=False`，但跨线程共用会让「读写」互相等）。WAL 下各开一条连接，
    读不挡写、写不挡读，这才是真并发。

    返回值（主线程只认这几个键）：

        {"status": "ok"|"skipped"|"failed", "why": str, "lines": [...],
         "errors": [...], "requests": int, "info": dict, "ms": int}
    """
    import lover_actions

    started = int(time.time() * 1000)
    ctx = None
    try:
        # 开连接 = `Store.__init__` → `migrate()`（**会写库**）。三条通道同时起线程、
        # 各跑一次 migrate 就会互相抢写锁。busy_timeout 现在是 15 秒，但真撞上大快照
        # 入库时仍可能超时 —— 那属于「等一下就好」，**不该**判成失败去退避 120 秒
        # （2026-11-19：实测 156 号 430 次、594 号 350 次失败，全是这一种）。
        # 所以这里只对「锁冲突」做短重试（0.3s / 0.6s），其它异常照旧直接抛。
        ctx = _load_ctx_with_retry(lover_actions.load_context, db_path,
                                   token=token, fv=fv,
                                   timeout=timeout if timeout is not None else 30.0)
        preview, why, info = build(ctx)
        if preview is None:
            return {"status": "skipped", "why": why, "lines": [], "errors": [],
                    "requests": 0, "info": info, "outcome": None,
                    "ms": int(time.time() * 1000) - started}
        if not preview.sendable:
            reason = "；".join(str(p) for p in (preview.problems or [])[:2]) or "没有可做的"
            return {"status": "skipped", "why": reason, "lines": [], "errors": [],
                    "requests": 0, "info": info, "outcome": None,
                    "ms": int(time.time() * 1000) - started}
        if sleep_ms:                      # 仅自检用：模拟「网络很慢」，测并发
            time.sleep(sleep_ms / 1000)
        # `auto=True`：过新鲜度闸（通道用的是本地库那份数据，过期就不许发）
        outcome = lover_actions.execute(preview, ctx, sender=sender,
                                       timeout=timeout, auto=True)
        if getattr(outcome, "need_refresh", False):
            # 被新鲜度闸挡下：下一拍还是同一份旧数据，重试一百次也一样 →
            # 让 `on_lane_done` 立刻对齐一次（那条路径就是「本地与服务端不同步」的主入口）。
            info = dict(info or {}, need_refresh=True, stale=True)
        return {"status": "ok" if outcome.ok else "failed", "why": outcome.summary(),
                "lines": list(outcome.lines), "errors": list(outcome.errors),
                "requests": len(preview.requests), "info": info, "outcome": outcome,
                "ms": int(time.time() * 1000) - started}
    except SystemExit as exc:
        return {"status": "skipped", "why": str(exc).strip(), "lines": [], "errors": [],
                "requests": 0, "info": {}, "outcome": None,
                "ms": int(time.time() * 1000) - started}
    except Exception as exc:  # noqa: BLE001 —— 单通道炸了不能带走整条流水线
        return {"status": "failed", "why": f"{type(exc).__name__}: {exc}", "lines": [],
                "errors": [str(exc)], "requests": 0, "info": {}, "outcome": None,
                "ms": int(time.time() * 1000) - started}
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass


# ============================================================================
# 自检
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    check("通道清单非空且 key 唯一",
          bool(LANES) and len({s.key for s in LANES}) == len(LANES),
          str([s.key for s in LANES]))
    check("十七条通道齐全（打卡/宝箱/广告/工厂/农田/蜂箱/垂钓/养殖/补货/出售/订单/鸟巢/市场/小动物/火车/熊猫/神秘商店）",
          {s.key for s in LANES} == {"checkin", "giftbox", "ad", "factory", "harvest",
                                     "hive", "fishery",
                                     "feed", "restock", "sell", "orders", "nest",
                                     "market", "npc", "train", "panda", "secretshop"},
          str(sorted(s.key for s in LANES)))
    check("宝箱通道：只开免费的、纯时间驱动（一轮写一次状态文件）、不参与排产互斥",
          LANE_BY_KEY["giftbox"].action_id == "farm.giftbox"
          and LANE_BY_KEY["giftbox"].page == "checkin"
          and LANE_BY_KEY["giftbox"].time_driven
          and LANE_BY_KEY["giftbox"].group == ""
          and "彩虹币" in LANE_BY_KEY["giftbox"].trigger,
          f'{LANE_BY_KEY["giftbox"].action_id}/{LANE_BY_KEY["giftbox"].group}')
    check("广告通道：纯时间驱动、有次数才领、每天上限 12 轮（默认关）",
          LANE_BY_KEY["ad"].action_id == "farm.ad"
          and LANE_BY_KEY["ad"].page == "checkin"
          and LANE_BY_KEY["ad"].time_driven
          and LANE_BY_KEY["ad"].group == ""
          and LANE_BY_KEY["ad"].max_per_day == 12,
          f'{LANE_BY_KEY["ad"].action_id}/{LANE_BY_KEY["ad"].max_per_day}')
    check("垂钓通道：条件驱动（读 msg_type=104）、与排产同组（会在鱼饵厂排产）",
          (not LANE_BY_KEY["fishery"].time_driven)
          and LANE_BY_KEY["fishery"].action_id == "farm.fishery.auto"
          and LANE_BY_KEY["fishery"].group == GROUP_PRODUCE
          and "left_time" in LANE_BY_KEY["fishery"].trigger,
          f'{LANE_BY_KEY["fishery"].group}/{LANE_BY_KEY["fishery"].trigger}')
    check("熊猫通道：10 分钟一轮、纯时间驱动（买完睡 2 小时由服务端推）",
          LANE_BY_KEY["panda"].interval_ms == 10 * 60_000
          and LANE_BY_KEY["panda"].time_driven
          and LANE_BY_KEY["panda"].max_per_day == 12
          and LANE_BY_KEY["panda"].action_id == "farm.panda",
          f'{LANE_BY_KEY["panda"].interval_ms}/{LANE_BY_KEY["panda"].time_driven}')
    check("火车通道：10 分钟一轮、纯时间驱动（车厢状态由服务端推）",
          LANE_BY_KEY["train"].interval_ms == 10 * 60_000
          and LANE_BY_KEY["train"].time_driven
          and LANE_BY_KEY["train"].action_id == "farm.train",
          f'{LANE_BY_KEY["train"].interval_ms}/{LANE_BY_KEY["train"].time_driven}')
    check("火车通道与排产同组（都要抢厂位/地块，不能同时跑）",
          LANE_BY_KEY["train"].group == GROUP_PRODUCE,
          str(LANE_BY_KEY["train"].group))
    check("小动物通道：10 分钟一轮、纯时间驱动（订单到场由服务端推）",
          LANE_BY_KEY["npc"].interval_ms == 10 * 60_000
          and LANE_BY_KEY["npc"].time_driven
          and LANE_BY_KEY["npc"].action_id == "farm.npc",
          f'{LANE_BY_KEY["npc"].interval_ms}/{LANE_BY_KEY["npc"].time_driven}')
    check("市场通道：纯时间驱动、跟着服务端的刷新点走（不是固定轮次）",
          LANE_BY_KEY["market"].time_driven
          and "next_refresh_time" in LANE_BY_KEY["market"].trigger,
          LANE_BY_KEY["market"].trigger)
    check("鸟巢通道是 30 分钟一轮、纯时间驱动",
          LANE_BY_KEY["nest"].interval_ms == 30 * 60_000
          and LANE_BY_KEY["nest"].time_driven,
          f"{LANE_BY_KEY['nest'].interval_ms} / {LANE_BY_KEY['nest'].time_driven}")
    check("鸟巢通道每天上限 50 轮（24 小时 48 轮 + 少量余量，不会无限重试）",
          LANE_BY_KEY["nest"].max_per_day == 50,
          str(LANE_BY_KEY["nest"].max_per_day))
    check("打卡通道每天最多 2 个发包轮（首次 + 一次重试，不会重复打）",
          LANE_BY_KEY["checkin"].max_per_day == 2,
          str(LANE_BY_KEY["checkin"].max_per_day))
    check("订单通道不设每日上限（max_per_day=0 = 一直跑；2026-10-30 用户拍板）",
          LANE_BY_KEY["orders"].max_per_day == 0,
          str(LANE_BY_KEY["orders"].max_per_day))
    check("每条通道都配了动作 id / 页面 / 正间隔 / 非负上限（0 = 不限）",
          all(s.action_id and s.page and s.interval_ms > 0 and s.max_per_day >= 0
              for s in LANES))
    check("库存补货/出售有独立通道（之前没有调度入口 → 开关形同虚设）",
          {"restock", "sell"} <= {s.key for s in LANES})

    # ---- 开库撞写锁：短重试（2026-11-19「database is locked」的第二刀）----
    class _NeedRetry(Exception):
        pass

    import sqlite3 as _sqlite3
    check("认得出「库被锁」这一类异常（只重试它，不重试业务错误）",
          _is_locked(_sqlite3.OperationalError("database is locked"))
          and _is_locked(_sqlite3.OperationalError("database table is locked"))
          and not _is_locked(_sqlite3.OperationalError("no such table: x"))
          and not _is_locked(RuntimeError("database is locked")),
          "类型/文案双判")

    tries = {"n": 0}

    def _flaky_loader(*_a, **_k):
        tries["n"] += 1
        if tries["n"] < 3:
            raise _sqlite3.OperationalError("database is locked")
        return "ctx-ok"

    check("撞锁两次 → 第三次成功（0.3s/0.6s 短重试，不判失败不去退避 120 秒）",
          _load_ctx_with_retry(_flaky_loader, "x", token=None, fv=None,
                               timeout=None) == "ctx-ok"
          and tries["n"] == 3, str(tries))
    tries["n"] = 0

    def _always_locked(*_a, **_k):
        tries["n"] += 1
        raise _sqlite3.OperationalError("database is locked")

    try:
        _load_ctx_with_retry(_always_locked, "x", attempts=2)
        gave_up = False
    except _sqlite3.OperationalError:
        gave_up = True
    check("一直锁着 → 试满次数后照旧抛（不无限等）", gave_up and tries["n"] == 2, str(tries))

    def _bad_loader(*_a, **_k):
        raise ValueError("token 坏了")

    try:
        _load_ctx_with_retry(_bad_loader, "x")
        raised = False
    except ValueError:
        raised = True
    check("非锁异常**一次就抛**（绝不重试业务错误）", raised)

    board = Board(rng=random.Random(7))
    now = 1_000_000
    ok, why = board.due("feed", now_ms=now, enabled=False)
    check("开关关着 → 不起（并说明原因）", not ok and "关" in why, why)
    ok, why = board.due("feed", now_ms=now)
    check("开着且没跑过 → 可以起一轮", ok, why)

    board.mark_start("feed", now_ms=now)
    check("开跑后 busy=True", board.state("feed").busy)
    check("同一条通道不会同时跑两轮", not board.due("feed", now_ms=now + 999_999)[0])
    ok, why = board.due("factory", now_ms=now)
    check("**别的通道不受影响**（这正是多线程要解决的：收工厂不再挡住其它事）", ok, why)

    board.mark_done("feed", ok=True, text="喂了 3 只", now_ms=now, requests=1,
                    src_sig="v1")
    check("结束后 busy=False、今日轮数 +1、成功清零连击",
          not board.state("feed").busy and board.state("feed").rounds_today == 1
          and board.state("feed").fails == 0)
    ok, why = board.due("feed", now_ms=now + 1_000, src_sig="v1")
    check("**发过包**的一轮 → 仍按间隔挡（文案写明是发包后礼让）",
          not ok and "发了 1 条包" in why, why)
    ok, _why = board.due("feed", now_ms=now + 10 * 60_000, src_sig="v1")
    check("过了间隔 → 又能跑", ok)

    # 2026-10-19：本地判定（0 发包）不该被「轮次」拖住
    local = Board(rng=random.Random(17))
    local.mark_start("harvest", now_ms=now)
    local.mark_done("harvest", ok=False, text="还没有成熟的", now_ms=now,
                    requests=0, src_sig="v1", next_due_ms=now + 30_000)
    ok, why = local.due("harvest", now_ms=now + 1_000, src_sig="v1")
    check("跳过的一轮（0 发包）→ 不再等「本轮间隔」，只等到点",
          not ok and "条件还不满足" in why and "到点" in why, why)
    ok, why = local.due("harvest", now_ms=now + 1_000, src_sig="v2")
    check("数据一变 → 立刻放行（新数据值得重算；这是唤醒，不是执行条件）", ok, why)
    ok, why = local.due("harvest", now_ms=now + 31_000, src_sig="v1")
    check("数据没变但本地算的到点时刻到了 → 自动跑（本地时钟，不靠轮次）", ok, why)
    ok, why = local.due("harvest", now_ms=now + 60_000, src_sig="v1")
    check("到点时刻已过（错过了）→ 立刻补跑一次，不等兜底", ok, why)
    local.mark_start("harvest", now_ms=now + 60_000)
    local.mark_done("harvest", ok=False, text="没有待办", now_ms=now + 60_000,
                    requests=0, src_sig="v1", next_due_ms=0)
    ok, why = local.due("harvest", now_ms=now + 61_000, src_sig="v1")
    check("算不出到点时刻 → 到兜底复算时间（只读库，不发包）",
          not ok and "条件还不满足" in why and "再查一次" in why, why)
    ok, _why = local.due("harvest", now_ms=now + 61_000 + LANE_BY_KEY["harvest"].recheck_ms,
                         src_sig="v1")
    check("兜底复算时间到 → 再本地判一次（时间驱动的状态不会漏）", ok, _why)

    # ---- 条件探针：**执行条件**与「数据变没变」彻底分开（2026-10-19 用户提问）----
    pr = Board(rng=random.Random(23))
    pr.mark_start("harvest", now_ms=now)
    pr.mark_done("harvest", ok=False, text="没有成熟地块", now_ms=now, requests=0,
                 src_sig="v1", next_due_ms=now + 600_000)
    ok, why = pr.due("harvest", now_ms=now + 1_000, src_sig="v1",
                     probe=Probe(PROBE_IDLE, "没有成熟地块"))
    check("探针说「未满足」→ 不跑，且原因写条件（不是「数据没变」）",
          not ok and "没有成熟地块" in why and "数据没变" not in why, why)
    ok, why = pr.due("harvest", now_ms=now + 1_000, src_sig="v1",
                     probe=Probe(PROBE_READY, "3 块成熟"))
    check("**条件一满足 → 数据没变、到点时刻还早，也照样立刻跑**", ok, why)
    pr.mark_start("harvest", now_ms=now + 1_100)
    pr.mark_done("harvest", ok=True, text="收了 3 块", now_ms=now + 1_100, requests=1,
                 src_sig="v1", next_due_ms=now + 600_000)
    ok, why = pr.due("harvest", now_ms=now + 5_000, src_sig="v1",
                     probe=Probe(PROBE_READY, "又有 1 块成熟"))
    check("条件满足时也只守 min_gap_ms 防抖（不是 interval 的 20 秒）",
          not ok and "礼貌" in why and "条件已满足" in why, why)
    ok, why = pr.due("harvest",
                     now_ms=now + 1_100 + LANE_BY_KEY["harvest"].min_gap_ms + 600,
                     src_sig="v1", probe=Probe(PROBE_READY, "又有 1 块成熟"))
    check("过了 min_gap_ms（8 秒）立刻跑，不等 interval_ms（20 秒）", ok, why)
    dn = Board(rng=random.Random(29))
    ok, why = dn.due("checkin", now_ms=now, src_sig="v1",
                     probe=Probe(PROBE_DONE, "今天已经想过宝宝啦"))
    check("探针说「今天已办完」→ 直接不起（打卡已打就连预演都不做）",
          not ok and "已经想过" in why, why)
    check("done 不会被「数据变了」翻案",
          not dn.due("checkin", now_ms=now, src_sig="v2",
                     probe=Probe(PROBE_DONE, "今天已经想过宝宝啦"))[0])
    dn.note_probe("checkin", Probe(PROBE_DONE, "今天已经想过宝宝啦"))
    check("运行态记下探针结论（状态行能回答「为什么不动」）",
          "已经想过" in dn.state("checkin").describe(now),
          dn.state("checkin").describe(now))

    # ---- 纯时间驱动（鸟巢）：数据指纹变了也不许翻案 ----
    td = Board(rng=random.Random(41))
    td.mark_start("nest", now_ms=now)
    td.mark_done("nest", ok=True, text="收了 1 巢", now_ms=now, requests=2,
                 src_sig="v1")
    ok, why = td.due("nest", now_ms=now + 60_000, src_sig="v2",
                     probe=Probe(PROBE_IDLE, "还差 29 分钟"))
    check("时间驱动的通道：数据变了（自己写了状态文件）也不跑 —— 否则每 2 秒自触发",
          not ok and "还差" in why, why)
    ok, why = td.due("nest", now_ms=now + 30 * 60_000, src_sig="v3",
                     probe=Probe(PROBE_READY, "距上次 30 分钟"))
    check("时间驱动：到点就放行（不看指纹）", ok, why)
    un = Board(rng=random.Random(31))
    un.mark_start("sell", now_ms=now)
    un.mark_done("sell", ok=False, now_ms=now, requests=0, src_sig="v1",
                 next_due_ms=now + 60_000)
    ok, why = un.due("sell", now_ms=now + 1_000, src_sig="v2",
                     probe=Probe(PROBE_UNKNOWN, "库还没开"))
    check("探针 unknown → 退回数据指纹逻辑（库没开也不能把通道卡死）", ok, why)
    hb = Board(rng=random.Random(37))
    hb.due("restock", now_ms=now, probe=Probe(PROBE_READY, "待补货 2 项"))
    hb.mark_start("restock", now_ms=now)
    hb.mark_done("restock", ok=False, text="预演：厂位满了", now_ms=now, requests=0,
                 src_sig="v1")
    ok, why = hb.due("restock", now_ms=now + 10_000, src_sig="v1",
                     probe=Probe(PROBE_READY, "待补货 2 项"))
    check("探针误报（预演说没事、0 发包）→ 按住一个兜底周期，不每 8 秒空转",
          not ok and "按住" in why, why)
    ok, why = hb.due("restock", now_ms=now + 10_000, src_sig="v2",
                     probe=Probe(PROBE_READY, "待补货 2 项"))
    check("按住期**来了新数据就作废**（用户腾了厂位再刷新，不该白等 90 秒）", ok, why)
    check("每条通道都写了「判定条件」（界面直接显示，不靠猜）",
          all(spec.trigger for spec in LANES),
          str([s.key for s in LANES if not s.trigger]))

    # 今日上限按「发包轮数」算，不是按本地判定次数
    cap_check = Board(rng=random.Random(19))
    cap_check.state("feed").sends_today = cap_check.state("feed").spec.max_per_day
    cap_check.state("feed").day = time.strftime("%Y-%m-%d", time.localtime(now / 1000))
    ok, why = cap_check.due("feed", now_ms=now)
    check("今日发包轮数达到上限 → 不再起", not ok and "发包" in why, why)
    cap_check.mark_start("feed", now_ms=now)
    cap_check.mark_done("feed", ok=False, text="跳过", now_ms=now, requests=0)
    check("跳过不计入发包上限（本地判定想跑多少次都行）",
          cap_check.state("feed").sends_today == cap_check.state("feed").spec.max_per_day)


    # 退避：连续失败 1 → 2 倍 → 封顶
    board.mark_start("sell", now_ms=now)
    board.mark_done("sell", ok=False, text="服务端 20007", now_ms=now, failed=True)
    st = board.state("sell")
    check("失败一次 → 退避 120 秒（基线）",
          st.backoff_until - now == DEFAULT_BACKOFF_MS, str(st.backoff_until - now))
    check("退避中不起一轮，文案写明连击次数",
          not board.due("sell", now_ms=now + 60_000)[0]
          and "退避" in board.due("sell", now_ms=now + 60_000)[1])
    board.mark_start("sell", now_ms=now + DEFAULT_BACKOFF_MS)
    board.mark_done("sell", ok=False, now_ms=now + DEFAULT_BACKOFF_MS, failed=True)
    check("连续失败第二次 → 退避翻倍（240 秒）",
          board.state("sell").backoff_until - (now + DEFAULT_BACKOFF_MS) == 2 * DEFAULT_BACKOFF_MS,
          str(board.state("sell").backoff_until - (now + DEFAULT_BACKOFF_MS)))
    for _ in range(10):
        board.mark_start("sell", now_ms=now)
        board.mark_done("sell", ok=False, now_ms=now, failed=True)
    check("退避有封顶（不会涨到几天）",
          board.state("sell").backoff_until - now <= MAX_BACKOFF_MS,
          str(board.state("sell").backoff_until - now))

    # 「没事可做」不算失败
    quiet = Board(rng=random.Random(3))
    quiet.mark_start("restock", now_ms=now)
    quiet.mark_done("restock", ok=False, text="没有需要补货的物品", now_ms=now)
    check("跳过（没事可做）不累计失败、不退避",
          quiet.state("restock").fails == 0 and quiet.state("restock").backoff_until == 0)
    check("跳过也计入「今日判定次数」（统计口径，不占发包上限）",
          quiet.state("restock").rounds_today == 1
          and quiet.state("restock").sends_today == 0)

    # 每日上限（按发包轮数）；**0 = 不限**（订单通道 2026-10-30 起就是 0，
    # 所以拿还留着兜底的「出售」通道验证上限语义）
    cap = Board(rng=random.Random(5))
    spec = cap.state("sell").spec
    cap.state("sell").sends_today = spec.max_per_day
    cap.state("sell").day = time.strftime("%Y-%m-%d", time.localtime(now / 1000))
    ok, why = cap.due("sell", now_ms=now)
    check("跑满每日发包上限 → 不再起", not ok and "发包" in why, why)
    next_day = now + 26 * 3600 * 1000
    ok, _why = cap.due("sell", now_ms=next_day)
    check("跨天自动清零（判定次数与发包轮数一起归零）",
          ok and cap.state("sell").rounds_today == 0
          and cap.state("sell").sends_today == 0)
    # 订单通道：上限 0 = 不限，发包再多也不挡（间隔/退避/互斥照旧管它）
    unlim = Board(rng=random.Random(5))
    unlim.state("orders").sends_today = 999_999
    unlim.state("orders").day = time.strftime("%Y-%m-%d", time.localtime(now / 1000))
    ok, why = unlim.due("orders", now_ms=now)
    check("订单通道不设每日上限（0 = 一直跑，发了 999999 轮也不挡）", ok, why)

    # 并发上限
    tiny = Board(rng=random.Random(9), max_parallel=1)
    tiny.mark_start("factory", now_ms=now)
    ok, why = tiny.due("harvest", now_ms=now)
    check("并发满 → 后面这条排不上，且写明几条在跑",
          not ok and "并发已满" in why, why)
    tiny.mark_done("factory", ok=True, now_ms=now)
    check("前一条跑完后名额释放", tiny.due("harvest", now_ms=now)[0])

    # 同组互斥：restock / orders / feed 都会排产 + 种地，不能同时跑
    group = Board(rng=random.Random(13), max_parallel=3)
    check("补货 / 订单 / 喂养在同一互斥组",
          {LANE_BY_KEY[k].group for k in ("restock", "orders", "feed")} == {GROUP_PRODUCE}
          and LANE_BY_KEY["factory"].group == "" and LANE_BY_KEY["harvest"].group == "",
          str({k: LANE_BY_KEY[k].group for k in LANE_BY_KEY}))
    group.mark_start("restock", now_ms=now)
    ok, why = group.due("orders", now_ms=now)
    check("同组已有一条在跑 → 另一条不起（否则两边都以为有空位，后到的吃 20003）",
          not ok and "同组" in why, why)
    ok2, _ = group.due("factory", now_ms=now)
    check("不同组不受影响（收工厂照跑）", ok2)
    group.mark_done("restock", ok=True, now_ms=now)
    check("前一条跑完后同组名额释放", group.due("orders", now_ms=now)[0])

    # 抖动：同一条通道两次抽的间隔不一样，但都在 ±spread 内
    roller = random.Random(11)
    gaps = [LANE_BY_KEY["feed"].gap_ms(roller) for _ in range(12)]
    spec = LANE_BY_KEY["feed"]
    check("间隔带抖动（不是固定整点）", len(set(gaps)) > 1, str(gaps[:4]))
    check("抖动幅度在 ±spread 内",
          all(spec.interval_ms * (1 - spec.spread) <= g <= spec.interval_ms * (1 + spec.spread)
              for g in gaps), f"{min(gaps)}~{max(gaps)}")

    # 数据指纹：只 stat 文件，写一下就变（判断「数据变了没有」的成本必须接近零）
    import tempfile as _tf

    sig_dir = Path(_tf.mkdtemp(prefix="lanes_sig_"))
    sig_db = sig_dir / "x.sqlite3"
    sig_db.write_bytes(b"a")
    sig_before = db_signature(sig_db)
    sig_db.write_bytes(b"ab")
    check("库指纹随写入变化（数据一变 → 通道立刻再判）",
          db_signature(sig_db) != sig_before, f"{sig_before} → {db_signature(sig_db)}")
    check("指纹是纯文件 stat（不读库、不发包）",
          db_signature(sig_dir / "不存在.sqlite3") == "0|0",
          db_signature(sig_dir / "不存在.sqlite3"))

    # `run_round`：真开一条临时库连接，builder 说「没事可做」→ skipped（不发包）
    import tempfile

    import lover_db

    tmp = Path(tempfile.mkdtemp(prefix="lover_lanes_selftest_"))
    try:
        store = lover_db.Store(tmp / "lanes.sqlite3")
        store.save_snapshot({"result": 1, "messages": [{"msg_type": 2, "op_time": now,
                                                        "warehouses": []}]},
                            {"note": "selftest"}, source="selftest", kind="selftest")
        store.close()

        def build_nothing(ctx):        # noqa: ANN001 —— 自检桩
            return None, "没有要做的事", {"probe": 1}

        result = run_round(tmp / "lanes.sqlite3", LANE_BY_KEY["restock"], build_nothing)
        check("run_round：没事可做 → skipped（不抛、不发包）",
              result["status"] == "skipped" and result["requests"] == 0, str(result))
        check("run_round：把 builder 的 info 原样带回（给闸门/探测用）",
              result["info"].get("probe") == 1)

        def build_boom(ctx):           # noqa: ANN001 —— 自检桩
            raise RuntimeError("故意炸一下")

        boom = run_round(tmp / "lanes.sqlite3", LANE_BY_KEY["sell"], build_boom)
        check("run_round：通道内部异常 → failed（不带走别的通道）",
              boom["status"] == "failed" and "故意炸一下" in boom["why"], str(boom["why"])[:60])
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

    # 真并发：两条通道各睡 300ms，总耗时应接近 300ms 而不是 600ms
    import threading

    marks: list[int] = []
    lock = threading.Lock()

    def worker():
        with lock:
            marks.append(int(time.time() * 1000))
        time.sleep(0.3)
        with lock:
            marks.append(int(time.time() * 1000))

    t0 = time.time()
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = (time.time() - t0) * 1000
    check("两条通道真的并行（2×300ms 总耗时 < 550ms）", elapsed < 550, f"{elapsed:.0f}ms")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"lover_lanes 自检：{passed}/{len(checks)} 项通过 ｜ 并发上限 {MAX_PARALLEL} 条")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(selftest())
