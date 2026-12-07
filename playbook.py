#!/usr/bin/env python3
"""玩法 / 建筑注册表：**一份元数据，三个消费者**。

为什么要有这个文件
------------------
项目里同一件事的说明散在四处：模块里的判据函数、页面上的文案、通道的 `trigger`、
自检的注释。改一处忘一处，就会出「火车车厢和明细对不上」那种事故（同一份 `msg_type=127`
被存成两份）。这里把**元数据**（字段名 / 状态取值 / 接口 / 错误码 / 由谁调度 / 落在哪 /
页面在哪）收成一份，判据**仍然只有模块里那一个函数**，注册表只用 `judge=` 指向它。

三个消费者：

1. **手册** — `python playbook.py --docs` 生成 `docs/手册/<key>.md` + 索引；
   查「鸟巢怎么判断 / 怎么发包 / 有什么错误码」，30 秒能翻到，不用在 6800 行变更记录里搜。
2. **自检** — `python playbook.py --selftest` 校验一致性：
   通道必须在 `LANE_BY_KEY` 里、写操作的 `id` 必须在 `actions.ACTIONS` 里、
   `judge` 必须能解析到真函数、接口路径必须真的出现在模块源码里。
3. **人** — 新增一个玩法时，先在这里写一条，再补模块；漏了哪一环自检会红。

⚠ 注册表**不存判据实现**，只存「字段名 / 取值 / 接口 / 错误码」这些元数据；
判据永远是 `judge="模块:函数"` 指过去的那一个。

    python playbook.py                 # 列出注册表（一表）
    python playbook.py --docs          # 生成 docs/手册/（索引 + 每玩法一页）
    python playbook.py --docs --out docs/手册
    python playbook.py --selftest      # 一致性自检
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

APP_ROOT = Path(__file__).resolve().parent
DOCS_DIR = APP_ROOT / "docs" / "手册"


# --------------------------------------------------------------------------- 结构

@dataclass(frozen=True)
class Seg:
    """一页数据来自哪个消息段。`key` 是段里的记录数组名（空 = 标量段）。"""

    msg_type: int
    key: str = ""
    note: str = ""


@dataclass(frozen=True)
class Api:
    """一次网络请求。`action` = 操作层里的动作 id（读接口留空）。"""

    path: str
    label: str
    mode: str = "read"          # read | write
    action: str = ""            # 写操作必填：必须在 `lover_actions.ACTIONS` 里
    body: str = ""              # 关键参数（人话，不是全量 body）
    module: str = ""            # 路径常量所在模块（用于校验）
    const: str = ""             # 常量名（给了就比对值）
    note: str = ""
    verify: bool = True         # 是否校验「这条路径真的出现在模块源码里」


@dataclass(frozen=True)
class Playbook:
    key: str
    name: str
    page: str                   # 页面 id（`PAGE_BUILDERS` 里那个）；"" = 这一页已下线
    building: str               # 建筑 / 入口（人话，含 item_id）
    group: str = "经营"          # 手册分组（日常 / 农场 / 经营 / 其他）
    lane: str = ""              # 主通道 key（`LANE_BY_KEY` 里那个；纯查看类可空）
    extra_lanes: tuple[str, ...] = ()   # 副通道（仓库同时归补货与出售）
    extra_pages: tuple[str, ...] = ()   # 同一份数据跨多页（仓库 = 谷仓 page_barn + 货仓 page_goods）
    data: tuple[Seg, ...] = ()
    states: tuple[tuple[str, dict], ...] = ()
    reads: tuple[Api, ...] = ()
    writes: tuple[Api, ...] = ()
    storage: str = ""           # 状态落在哪（库表 / checkin_state.json#段）
    judge: str = ""             # "模块:函数" —— 判据的唯一出处
    errors_from: str = ""       # "模块:RESULT_NOTES" —— 错误码表的出处
    watch: str = ""             # 名单 / 策略文件
    notes: str = ""             # 一句关键纪律
    selftest: str = ""          # 自检入口
    extra: tuple[tuple[str, str], ...] = field(default_factory=tuple)


# --------------------------------------------------------------------------- 注册表

_CORE: tuple[Playbook, ...] = (
    Playbook(
        key="train", name="火车", page="train", lane="train",
        building="火车 700201~（`train_list[].train_item_id`）",
        data=(Seg(127, "train_list", "整份火车状态 + 每节车厢的 box_list"),
              Seg(3, "warehouses", "同一份全景里的仓库 = 装箱用的「仓库」列")),
        states=(("train_status", {0: "未装满", 1: "已发车", 2: "等待取货"}),
                ("box_status", {0: "未装箱", 1: "已装箱", 2: "可领奖"})),
        reads=(Api("/v1/game/farm/panorama", "全景（只读，一轮 1 条）",
                   module="farm_train", const="PATH_PANORAMA"),),
        writes=(
            Api("/v1/game/farm/train/collect", "领奖（一列一条）", "write",
                action="farm.train", body="train_item_id + slots=700201:2,700201:3",
                module="farm_train", const="PATH_COLLECT",
                note="slots 是 `<列车>:<车厢>` 逗号拼接；回执 127 带**领完后的新需求**，"
                     "必须合回落盘状态，否则页面会滞后到下一轮"),
            Api("/v1/game/farm/train/containerize", "装箱（一节一条）", "write",
                action="farm.train",
                body="containerized_farm_id + slot + rainbow_coin=0 + train_item_id",
                module="farm_train", const="PATH_LOAD",
                note="`rainbow_coin` 恒 0：缺货在本地拦下，绝不花彩虹币补齐"),
        ),
        storage="`checkin_state.json` 的 `farm_train` 段（trains / stock / demand / checked_at）",
        judge="farm_train:segment_from_document",
        errors_from="farm_train:RESULT_NOTES",
        watch="`data/accounts/<号>/train_watch.json`（空名单 = 不限种类）",
        notes="判据只有一份：页面、通道探针、落盘同步都调 `segment_from_document()`；"
              "`checked_at` 是「自动通道上一轮」的时刻，同步新快照时**不能改它**。",
        selftest="`python farm_train.py --selftest`（94 条：签名回归 / 解析 / 排产 / 同步）",
    ),
    Playbook(
        key="orders", name="订单", page="orders", lane="orders",
        building="订单板（槽位 1~7，`msg_type=15`）",
        data=(Seg(15, "orders", "订单板（query 响应与全景都会刷新它）"),
              Seg(226, "orderCount / boxList",
                  "当日完成单数 + 每日奖励两档（10 / 20 单，`getStatus` 0 未达成 / 1 可领 / 2 已领）"),
              Seg(102, "warehouses[].items_inc", "领宝箱到手物品")),
        states=(("status", {0: "待提交", 1: "已完成待领奖"}),
                ("time_left", {-1: "无倒计时", ">0": "倒计时中（这单先交不了）"})),
        reads=(Api("/v1/game/farm/order/query", "取订单（两次至少隔 3 秒）",
                   module="order_lover", const=""),),
        writes=(Api("/v1/game/farm/order/accomplish", "提交一单", "write",
                    action="order.submit", body="order_id + by_rainbow_coin=0",
                    module="order_lover", const=""),
                Api("/v1/game/farm/order/reward", "领奖", "write", action="order.reward",
                    body="order_id", module="order_lover", const="",
                    note="交单后要满 10 秒服务端才标完成；本地按 submit_ms 先等够"),
                Api("/v1/game/farm/order/refuse", "删单（同槽位立刻换新单）", "write",
                    action="order.refuse", body="order_id", module="order_lover", const="",
                    note="20145「未到显示时间」= 这单删不了，记黑名单 10 分钟，"
                         "**不要当整轮失败**（会退避 10 分钟，把可提交的单拖住）"),
                Api("/v1/game/farm/order/boxreward", "领每日奖励宝箱（10 / 20 单档）", "write",
                    action="order.box", body="box_index=10|20（只有这一个业务参数）",
                    module="order_lover", const="",
                    note="只领 `getStatus=1` 的档；一档一条，失败即停。"
                         "响应 msg 226 带回新的 orderCount / boxList")),
        storage="SQLite `order_board` 表 + meta `orders.daily`（`lover.sqlite3`）",
        judge="order_lover:check_order",
        errors_from="order_lover:RESULT_NOTES",
        watch="`store_policy` 的三条删单规则（名单 / 零库存且不自动生产 / 超过 n 小时）",
        notes="自动一轮：取单 → 领奖 → 按规则删单 → 缺货排产 → **逐单提交（默认最多 3 单）** "
              "→ 等 10 秒 → 再取一次领奖 → 顺带领每日奖励（够 10 / 20 单才发）。"
              "删单与提交都受 `store_policy` 约束。",
        selftest="`python order_lover.py --selftest`（81 条：签名 / 判定 / 删单 / 一轮多单 / "
                 "每日奖励档位）",
    ),
    Playbook(
        key="nest", name="鸟巢", page="nest", lane="nest",
        building="鸟巢（`gardennest`，`msg_type=466`）",
        data=(Seg(466, "nestList", "每个巢的 status / currCount"),
              Seg(102, "warehouses", "收获回执的 items_inc")),
        states=(("status", {0: "飞行中", 1: "已满（可收）", 2: "空巢"}),),
        reads=(Api("/v1/game/farm/gardennest/nestlist", "查巢（一轮 1 条）",
                   module="farm_nest", const="PATH_LIST"),),
        writes=(Api("/v1/game/farm/gardennest/collect", "收一个巢", "write",
                    action="farm.nest", body="item_id（巢的 item_id，不是槽位号）",
                    module="farm_nest", const="PATH_COLLECT",
                    note="`currCount>0` 才值得发；有几件收几件，不等攒满"),),
        storage="`checkin_state.json` 的 `farm_nest` 段",
        judge="farm_nest:shape_nest",
        errors_from="",
        watch="无（鸟巢不收名单控制）",
        notes="这一条是**纯时间驱动**（30 分钟一轮）：存量只存在于服务端，"
              "本地那份 nestList 判不出「现在有几件」，条件驱动没有意义。",
        selftest="`python farm_nest.py --selftest`",
    ),
    Playbook(
        key="market", name="市场", page="market", lane="market",
        building="农场市场（5 格货架，`msg_type=920`）",
        data=(Seg(920, "market", "货架：item_id / count / coin / soldOut"),
              Seg(2, "gold_coin", "金币余额（低于下限一格都不买）")),
        states=(("soldOut", {0: "在售", 1: "已售空"}),),
        reads=(Api("/v1/game/farm/market/query", "查货架 + 下次刷新时刻",
                   module="farm_market", const="PATH_QUERY", note="刷新点由服务端给，不猜周期"),),
        writes=(Api("/v1/game/farm/market/buy", "买一格", "write", action="farm.market",
                    body="id = **槽位号**（不是 item_id）+ coin = 那一格总价",
                    module="farm_market", const="PATH_BUY", note="金币低于下限时一格都不买"),),
        storage="`checkin_state.json` 的 `farm_market` 段",
        judge="farm_market:shape_item",
        errors_from="",
        watch="`data/accounts/<号>/market_watch.json`（物品名单 + 金币下限）",
        notes="**纯时间驱动**，但节奏是服务端的 `next_refresh_time`（实测 23:00 整）；"
              "买完再查这个值不变。",
        selftest="`python farm_market.py --selftest`",
    ),
    Playbook(
        key="panda", name="熊猫侦探社", page="panda", lane="panda",
        building="熊猫侦探社（`msg_type=29`）",
        data=(Seg(29, "REDPANDA_INFO", "雇佣 / 睡觉 / 结果有效期 / 雇佣卡"),
              Seg(32, "items", "find 回执：三档报价 ×2/×4/×6"),
              Seg(31, "sleep_left_time", "buy 回执：买完要睡 2 小时")),
        states=(("hired", {0: "未雇佣（绝不自动花彩虹币）", 1: "在岗"}),
                ("sleeping", {0: "醒着", 1: "睡觉中（买完要睡 2 小时）"}),
                ("has_result", {0: "没有结果（findItemLeftTime=-2）", 1: "有结果待买（3 小时过期）"})),
        reads=(Api("/v1/game/farm/panorama", "全景（`msg_type=29` 就是状态）",
                   module="farm_panda", const="PATH_PANORAMA"),
               Api("/v1/game/farm/panda/query", "单独查一次状态",
                   module="farm_panda", const="PATH_QUERY"),),
        writes=(Api("/v1/game/farm/panda/find", "找物（免费）", "write", action="farm.panda",
                    body="item_id", module="farm_panda", const="PATH_FIND"),
                Api("/v1/game/farm/panda/buy", "买数量最多那档", "write", action="farm.panda",
                    body="only_id = 那一档的 id", module="farm_panda", const="PATH_BUY"),
                Api("/v1/game/farm/panda/hire", "雇佣（**只手动**，花彩虹币）", "write",
                    action="farm.panda.hire", body="hire_id 1/2/3 = 15/60/100 彩虹币",
                    module="farm_panda", const="PATH_HIRE",
                    note="自动化里一条都不发 —— 花彩虹币必须人来点"),
                Api("/v1/game/farm/panda/refuse", "放弃这次结果", "write",
                    action="farm.panda", body="无参数", module="farm_panda", const="PATH_REFUSE"),),
        storage="`checkin_state.json` 的 `farm_panda` 段（info / offers / bought）",
        judge="farm_panda:segment_from_document",
        errors_from="farm_panda:RESULT_NOTES",
        watch="`data/accounts/<号>/panda_watch.json`（目标物品 + 自动找 / 自动买开关）",
        notes="「两小时间隔」不是 find 的冷却，是**买完要睡**；结果 3 小时不买就过期。"
              "同步新快照时 `offers` 跟着 `has_result` 走：结果没了就清掉旧报价。",
        selftest="`python farm_panda.py --selftest`（88 条）",
    ),
    Playbook(
        key="secretshop", name="神秘商店", page="secretshop", lane="secretshop",
        building="神秘商店（`secretshop` 直连接口，**每天 20:00 刷新**）",
        data=(Seg(0, "coupon_shop", "彩券商店：每件商品的 cost / item_id / buy_count_left"),
              Seg(0, "crystal_shop", "水晶商店：同上")),
        states=(("buy_count_left", {-1: "不限次（扭蛋券）", 0: "已兑完", 1: "还剩 1 次"}),
                ("gacha", {0: "扭蛋券不自动兑换", 1: "扭蛋券按开关 + 保底自动兑换"})),
        reads=(Api("/v1/game/farm/secretshop", "拉两个商店的当前商品（只读）",
                   module="farm_secretshop", const="PATH_SHOP"),),
        writes=(Api("/v1/game/farm/secretshop/buy", "兑换一件", "write",
                    action="farm.secretshop.buy",
                    body="type=商店号(1 彩券 / 2 水晶) & item_id & rainbow_coin=0",
                    module="farm_secretshop", const="PATH_BUY"),),
        storage="`checkin_state.json` 的 `farm_secretshop` 段（offers / next_refresh_ms / buys）",
        judge="farm_secretshop:plan",
        watch="`data/accounts/<号>/secretshop_watch.json`（自动兑换名单 + 扭蛋券开关 + 两张保底）",
        notes="货币 10 种：彩券 910001~910005、水晶 911001~911005；扭蛋券 200005 两个商店都有、"
              "**不限次**，所以「自动兑换」会重复换到不够钱 / 触保底 / 到单轮上限。"
              "`rainbow_coin` 恒 0（绝不用彩虹币补差价）。刷新点听服务端的 `next_refresh_time`，"
              "没带就按每天 20:00 算。",
        selftest="`python farm_secretshop.py --selftest`（36 条）",
    ),
    Playbook(
        key="npc", name="小动物", page="npc", lane="npc",
        building="小动物找物品（订单池 `msg_type=16`）",
        data=(Seg(16, "orders", "订单池：slot / items / appear_left_time"),
              Seg(3, "warehouses", "同一份全景的库存（够不够交）")),
        states=(("status", {1: "挂着（可交付）", "其它": "不碰"}),
                ("appear_left_time", {">0": "小动物还没到场（交不了）", "<=0": "已到场"})),
        reads=(Api("/v1/game/farm/panorama", "全景（订单池就在里面，一轮 1 条）",
                   module="farm_npc_order", const="PATH_PANORAMA"),),
        writes=(Api("/v1/game/farm/npc/order/complete", "按名单完成", "write",
                    action="farm.npc", body="order_id + rainbow_coin=0",
                    module="farm_npc_order", const="PATH_COMPLETE"),
                Api("/v1/game/farm/npc/order/refuse", "取消（名单外）", "write",
                    action="farm.npc", body="order_id",
                    module="farm_npc_order", const="PATH_REFUSE"),),
        storage="`checkin_state.json` 的 `farm_npc` 段",
        judge="farm_npc_order:segment_from_document",
        errors_from="farm_npc_order:RESULT_NOTES",
        watch="`data/accounts/<号>/npc_order_watch.json`（名单 + mode=all/any）",
        notes="`rainbow_coin` 恒 0；缺货的单只跳过、不取消（等收获补上）；"
              "完成/取消后服务端立刻补一单到同槽位，新单留到下一轮。",
        selftest="`python farm_npc_order.py --selftest`（72 条）",
    ),
)

_EXTRA: tuple[Playbook, ...] = (
    # ---------------- 日常 ----------------
    Playbook(
        key="checkin", name="每日想你（打卡）", page="checkin", group="日常",
        lane="checkin",
        building="小程序链路 `mp.welove520.com`（不在农场全景里）",
        states=(("punch.punched", {0: "今天还没打", 1: "今天已打（再打回 2205）"}),
                ("month.streak", {"n": "连签 n 天（由 punchData 逐日推算）"})),
        reads=(Api("https://mp.welove520.com/v1/mp", "只读刷新：月历 / 纪念日 / 爱情树",
                   module="checkin_lover", const="", verify=False),),
        writes=(Api("/v1/mp/daily/miss", "今天想你（打卡）", "write",
                    action="checkin.daily", body="form_id=0",
                    module="checkin_lover", const="", verify=False,
                    note="同一天重复打会回 2205，不算失败；一天只发一次"),
                Api("/tree（tree.welove520.com）", "爱情树一键日常", "write",
                    action="checkin.tree", module="checkin_lover", const="", verify=False,
                    note="浇水 / 施肥 / 领奖按当天状态走，具体分支见 `checkin_lover`")),
        storage="`checkin_state.json`（punch / month / tree / anniversaries）",
        judge="checkin_lover:analyze",
        notes="农场之外的第二条链路（不用 sig 签名，用同一个 token）；节奏是**一天一次**，"
              "`max_per_day=2` 只给一次失败重试。",
        selftest="`python checkin_lover.py --selftest`（31 条，全走假传输）",
    ),
    Playbook(
        key="signin", name="农场签到", page="checkin", group="日常",
        building="农场签到（sig 链路，`msg_type=119`）",
        data=(Seg(119, "", "签到回执 / 当天状态"),),
        states=(("signed", {0: "今天没签", 1: "今天已签（lasting_days 是连签）"}),),
        writes=(Api("/v1/game/farm/signin", "签到（一条请求，无业务参数）", "write",
                    action="farm.signin", body="空 body（只要签名）",
                    module="farm_signin", const="PATH"),),
        storage="`checkin_state.json` 的 `farm_signin` 段",
        judge="farm_signin:digest",
        notes="回执带 `lasting_days`；「⟳ 获取最新数据」时会用全景里的段同步判据，"
              "所以在游戏里手签之后页面也会跟着变。",
        selftest="`python farm_signin.py --selftest`",
    ),
    Playbook(
        key="giftbox", name="农场宝箱", page="checkin", group="日常", lane="giftbox",
        building="宝箱（`msg_type=2.gift_box`）",
        data=(Seg(2, "gift_box", "box_id / cost / free / level"),
              Seg(101, "random_box", "开箱结果（exp）")),
        states=(("box.free", {0: "要花彩虹币", 1: "免费箱（才自动开）"}),),
        writes=(Api("/v1/game/farm/giftbox/open", "开箱", "write", action="farm.giftbox",
                    body="box_id + rainbow_coin=0",
                    module="farm_giftbox", const="PATH_OPEN",
                    note="**只开 free=1 的箱子**；要花彩虹币的一律不碰"),
                Api("/v1/game/farm/giftbox/del", "放弃（只手动）", "write",
                    action="farm.giftbox", body="box_id",
                    module="farm_giftbox", const="PATH_GIVEUP")),
        storage="`checkin_state.json` 的 `farm_giftbox` 段（box / opened / opens）",
        judge="farm_giftbox:digest",
        notes="取数时会 `sync_snapshot` 把判据对齐（以前只有开箱才写，页面会停在上次的价格）。",
        selftest="`python farm_giftbox.py --selftest`",
    ),
    Playbook(
        key="ad", name="农场广告奖励", page="checkin", group="日常", lane="ad",
        building="广告视频（`msg_type=172.ad_leftcounts`）",
        data=(Seg(172, "ad_leftcounts", "各类广告剩余次数"),
              Seg(142, "ad_reward", "随机奖励结果（items / left_count）")),
        states=(("lefts", {">0": "还有次数可领", 0: "今天领完了"}),),
        writes=(Api("/v1/game/farm/ad-video/view", "领一次广告奖励", "write",
                    action="farm.ad", body="type（奖励类型）",
                    module="farm_ad_reward", const="PATH_VIEW"),
                Api("/v1/game/farm/ad-video/obtain/accEnergy", "领体力", "write",
                    action="farm.ad", body="无业务参数",
                    module="farm_ad_reward", const="PATH_ENERGY")),
        storage="`checkin_state.json` 的 `farm_ad` 段（lefts_now / claimed）",
        judge="farm_ad_reward:digest",
        notes="「总览」与「每日想你」两处都读 `lefts_now`，**同一个口径**（`lefts_of`）；"
              "`claimed` 是这一轮领了几次，不参与显示。",
        selftest="`python farm_ad_reward.py --selftest`",
    ),
    # ---------------- 农场 ----------------
    Playbook(
        key="fields", name="农田（种植 / 收获）", page="fields", group="农场",
        lane="harvest",
        building="地块 `fields[]`（作物，`msg_type=2`）",
        data=(Seg(2, "fields", "每块地：item_id / plant_time / left_time / status"),),
        states=(("left_time", {"<=0": "成熟可收", ">0": "还在长（按墙钟递减）"}),
                ("status", {0: "空地", "其它": "已种 / 锁定（见页面行）"})),
        reads=(Api("/v1/game/farm/panorama", "全景（地块状态）",
                   module="farm_train", const="PATH_PANORAMA"),),
        writes=(Api("/v1/game/farm/crops/harvest", "收一块地", "write",
                    action="harvest.ripe", body="field_id",
                    module="harvest_lover_crops", const="ENDPOINT_PATH",
                    note="成熟即收，不设块数/轮次上限（用户 2026-10-20 明确要求）"),
                Api("/v1/game/farm/crops/plant", "种一块地", "write",
                    action="plant.all", body="field_id + item_id",
                    module="plant_lover_crops", const="ENDPOINT_PATH")),
        storage="SQLite `farm_field`（地块）+ `plant_log` / `harvest_log`（流水）",
        judge="lover_tick:scan_fields",
        notes="到期时刻本地按 `plant_time + 配置时长` 算，**不吃快照年龄**：快照旧了照样收；"
              "种植回写会把 `left_time` 写成「刚种满时长」，所以倒计时跟墙钟走。",
        selftest="`python harvest_lover_crops.py --selftest` · `python plant_lover_crops.py --selftest`",
    ),
    Playbook(
        key="orchard", name="果园花圃", page="orchard", group="农场",
        building="果树 `fruit_trees[]` / 花丛 `flower_bushes[]`（`msg_type=2`）",
        data=(Seg(2, "fruit_trees", "果树：produce_start_time / left_time / 状态"),
              Seg(2, "flower_bushes", "花丛：同上，枯萎/枯竭另有字段")),
        states=(("collect_count", {"<3": "已收 x/4 次（还在长）",
                                   "3": "收满 3 次：rc=0 枯萎待复活 / rc=1 复活后重新长第 4 次",
                                   ">=4": "收满 4 次 —— 只能砍"}),
                ("revive_count", {"0": "没复活过（收满 3 次就是枯萎）",
                                  ">=1": "复活过 1 次（上限抬到 4 次；再收满只能砍）"}),),
        writes=(Api("/v1/game/farm/fruit/harvest", "收获（果树）", "write",
                    action="farm.orchard.harvest", body="tree_id",
                    module="farm_terrain", const="PATH_TREE_HARVEST"),
                Api("/v1/game/farm/tree/revive", "复活（果树）", "write",
                    action="farm.orchard.revive", body="tree_id（花金币）",
                    module="farm_terrain", const="PATH_TREE_REVIVE"),
                Api("/v1/game/farm/tree/requestRevive", "请好友复活（果树）", "write",
                    action="farm.orchard.request", body="tree_id",
                    module="farm_terrain", const="PATH_TREE_REQUEST"),
                Api("/v1/game/farm/tree/clean", "砍伐（**不可逆**）", "write",
                    action="farm.orchard.clean", body="tree_id",
                    module="farm_terrain", const="PATH_TREE_CLEAN"),
                Api("/v1/game/farm/flowerbush/revive", "复活（花丛）", "write",
                    action="farm.orchard.revive", body="bush_id",
                    module="farm_terrain", const="PATH_BUSH_REVIVE")),
        storage="SQLite `farm_terrain`（果树 / 花丛）",
        judge="farm_terrain:rows_of",
        notes="果树**总共可收 4 次**（2026-10-30 文档抓包）：收满 3 次枯萎（此时 `revive_count` "
              "**仍是 0**），复活成功那一下才变 1、上限抬到 4 次，第 4 次收满就只能砍。"
              "`revive_count` 是「复活过几次」，**不是**枯萎标记 —— 这条读过反，改回来过。"
              "页面一棵一行（状态 ｜ 剩余 ｜ 已收次数 ｜ 操作都在同一行），卡片墙已删。"
              "这一行**没有自动通道**（砍伐不可逆，不自动化）；收获可一键，复活/砍伐逐棵点。"
              "花丛只产花蜜、没有「收获」—— 收蜜在**蜂箱**（见「蜂箱」那一页）。",
        selftest="`python farm_terrain.py --selftest`",
    ),
    Playbook(
        key="hive", name="蜂箱", page="orchard", group="农场", lane="hive",
        building="蜂箱 `beehives[]`（107001，Lv39，随全景 `msg_type=2` 下发）",
        data=(Seg(2, "beehives", "蜂箱：`collect_count` 箱内存蜜 / `bee_count` 蜜蜂数"),
              Seg(2, "flower_bushes", "上游：花丛的花蜜由蜜蜂搬进蜂箱（花丛本身不能收）")),
        states=(("collect_count", {"<100": "还在攒（要满 100 才能收，实测 50 时回 20046）",
                                   ">=100": "满箱 —— 可收（手动 / 自动同一条判据）"}),),
        reads=(Api("/v1/game/farm/panorama", "全景（只读，一轮 1 条）",
                   module="farm_train", const="PATH_PANORAMA"),),
        writes=(Api("/v1/game/farm/beehive/harvest", "收蜂糖（一只一条）", "write",
                    action="farm.hive.harvest",
                    body="beehive_id + item_id=211001（**产物**，不是蜂箱的 107001）",
                    module="farm_terrain", const="PATH_BEEHIVE_HARVEST",
                    note="2026-10-29 抓包逐字：字段名是 `beehive_id`（不是 `id`）。"
                         "蜂糖走两跳配置：107001 蜂箱 → 104010 蜜蜂 → 211001 蜂糖"),),
        storage="SQLite `farm_terrain`（`kind='beehives'`）",
        judge="farm_terrain:hive_ready",
        errors_from="farm_terrain:RESULT_NOTES",
        notes="蜂糖**不是种的**：蜜蜂把花丛的花蜜搬进蜂箱攒成蜂糖，所以「缺蜂糖去补种」是错的。"
              "**箱内蜜满 100 才能收**（用户 2026-10-29 确认；实测 50 蜜时回 `20046`）。"
              "收之前先保证数据是新的 —— 第一次被拒就是拿过期快照（显示 100、实际 50）去收的："
              "所以被拒会先刷一次全景再判，自动通道另有 10 分钟时效闸 + 30 分钟退避。",
        selftest="`python farm_terrain.py --selftest`",
    ),
    Playbook(
        key="fishery", name="鱼饵垂钓", page="fishery", group="农场", lane="fishery",
        building="熊猫垂钓大师 `105026`（Lv27，渔场）+ 鱼饵工厂 `105027`（Lv27）",
        data=(Seg(104, "", "垂钓周期：`left_time` / `fish_count` / `last_fish_time` / `op_time`"),
              Seg(2, "factories", "两座建筑本体 + `products[]`（渔场的产物就是钓上来的海鲜）"),
              Seg(3, "warehouses", "诱饵与海鲜的库存（category 2）")),
        states=(("left_time", {"-1": "现在可以垂钓（`<=0` 同义）",
                              ">0": "周期冷却中，`op_time + left_time` 才是下一周期"}),
                ("fish_count", {"0~1": "本周期还能再钓", "2": "本周期已钓满，等下一周期"}),),
        reads=(Api("/v1/game/farm/panorama", "全景（周期 + 两座厂的队列，只读）",
                   module="farm_train", const="PATH_PANORAMA"),),
        writes=(Api("/v1/game/farm/fishery/fish", "垂钓一次（耗 1 份诱饵）", "write",
                    action="farm.fishery.fish",
                    body="fishery_id + seafood_id + rainbow_coin=undefined",
                    module="farm_fishery", const="PATH_FISH",
                    note="2026-10-29 抓包逐字（172 字节，sig 可复现）：`fishery_id` 是渔场实例 id，"
                         "`seafood_id` 是**要钓的海鲜**（207001/207002/207003），"
                         "`rainbow_coin` 是字面量 undefined（不是 0）"),
                Api("/v1/game/farm/factory/harvest", "收垂钓产物（10 秒后）", "write",
                    action="factory.harvest", body="factory_id=渔场 id + product_ids",
                    module="factory_lover", const="PATH_HARVEST",
                    note="渔场的产物走**普通**工厂收获：`factory_id` 就是 `fishery_id`"),
                Api("/v1/game/farm/factory/produce", "鱼饵厂排产诱饵（一锅 1 份）", "write",
                    action="factory.produce", body="factory_id=鱼饵厂 id + item_id=诱饵",
                    module="factory_lover", const="PATH_PRODUCE"),),
        storage="`raw_segment`（`msg_type=104`）+ `meta: fishery.state`（发包回写）"
                "；库存与上下限在 `item_policy`",
        judge="farm_fishery:plan_round",
        errors_from="farm_fishery:RESULT_NOTES",
        notes="**不是普通工厂**：渔场的生产动作是 `fishery/fish`，`factory/produce` 对它无效。"
              "一次耗 1 份诱饵、产 1 件海鲜、10 秒完工，再用 `factory/harvest` 收；"
              "渔场只有 **1 个槽位**，所以顺序必须是「收 → 钓 → 等 10 秒 → 收」。"
              "**一个周期最多钓 2 次**（`fish_count`），之后 `left_time>0`，"
              "到 `op_time + left_time` 才开下一周期（实测 ≈3 小时）。"
              "诱饵低于下限时在鱼饵厂排产（配方见配置表 `material`）。"
              "⚠ 这 6 件（206001~3 / 207001~3）由本页专管，谷仓/货仓的监控清单不再列它们。",
        selftest="`python farm_fishery.py --selftest`",
    ),
    Playbook(
        key="factories", name="工厂", page="factories", group="农场",
        lane="factory",
        building="工厂 `factories[]`（**不含饲料厂 105001**，那边归养殖页）",
        data=(Seg(2, "factories", "每座厂：id / item_id / capacity / products[]"),),
        states=(("product.left_time", {"<=0": "完工待收", ">0": "在产（剩余时长）"}),),
        reads=(Api("/v1/game/farm/panorama", "全景（工厂队列）",
                   module="farm_train", const="PATH_PANORAMA"),),
        writes=(Api("/v1/game/farm/factory/harvest", "收一座厂的完工产品", "write",
                    action="factory.harvest", body="factory_id（同厂多个 product 合并一条）",
                    module="factory_lover", const="PATH_HARVEST"),
                Api("/v1/game/farm/factory/produce", "排产", "write",
                    action="factory.produce", body="factory_id + item_id + times",
                    module="factory_lover", const="PATH_PRODUCE"),
                Api("/v1/game/farm/factory/producecancel", "取消这锅", "write",
                    action="factory.cancel", body="factory_id + product_id",
                    module="factory_lover", const="PATH_CANCEL")),
        storage="SQLite `farm_factory` + `farm_factory_product`（队列）",
        judge="factory_lover:is_ready_product",
        notes="「待收」只认 `is_ready_product`：`left_time` **缺失 ≠ 完工**"
              "（曾把刚排上的锅画成待收）。饲料厂（105001）不在这里，见「养殖」。",
        selftest="`python factory_lover.py --selftest`（52 条）",
    ),
    Playbook(
        key="yards", name="养殖（动物 / 饲料厂）", page="yards", group="农场",
        lane="feed",
        building="兽栏 `yards[]` + 动物 + **饲料厂 105001**（两座一起产）",
        data=(Seg(2, "yards", "每栏的动物状态"),
              Seg(2, "factories", "饲料厂的槽位与在产（105001）"),
              Seg(3, "warehouses", "饲料库存（喂之前看够不够）")),
        states=(("animal", {"idle": "空闲可喂", "producing": "在产（有产物待收）"}),
                ("feed", {"1": "一份饲料喂一只", "3": "一锅产 3 份"})),
        writes=(Api("/v1/game/farm/animals/feed", "喂一座栏", "write",
                    action="animal.feed", body="yard_id + animal_ids[]",
                    module="feed_lover_animals", const="ENDPOINT_PATH"),
                Api("/v1/game/farm/animals/harvest", "收一座栏的产物", "write",
                    action="animal.harvest", body="yard_id + animal_ids[]",
                    module="feed_lover_animals", const="ENDPOINT_HARVEST_PATH"),
                Api("/v1/game/farm/factory/produce", "饲料缺了排产（两座厂分摊）", "write",
                    action="animal.auto", body="factory_id + item_id + times",
                    module="factory_lover", const="PATH_PRODUCE",
                    note="缺口按各厂空位分摊，**原料跨厂累计扣**（谷仓是全号共享的）")),
        storage="SQLite `farm_yard` + `farm_yard_animal`；饲料在 `farm_factory*`",
        judge="feed_lover_animals:pick_animals",
        notes="三量口径：能喂几只 = 现有 + 本轮会收；还要不要排产 = 缺 − (现有+待收+**在产**)，"
              "所以不会每轮重复排产。收产物会按仓库上限截断。",
        selftest="`python feed_lover_animals.py --selftest`（110 条）",
    ),
    Playbook(
        key="warehouses", name="仓库（谷仓 / 货仓 · 补货 / 出售）", page="barn", group="农场",
        lane="restock", extra_lanes=("sell",), extra_pages=("goods",),
        building="仓库 `warehouses[]`：谷仓 category 1（作物 / 果树花丛）→ `barn` 页，"
                 "货仓 category 2（工厂产物 / 养殖产物）→ `goods` 页（按工厂分组排序）",
        data=(Seg(3, "warehouses", "每类仓库的 items[]（item_id / count）"),),
        states=(("policy", {"min/max": "逐物品上下限（0 = 不限）", "auto_produce": "是否自动生产"}),
                ("sale", {"超上限": "现有 > max_count 才卖"})),
        writes=(Api("/v1/game/farm/market/sale", "出售超上限的物品", "write",
                    action="warehouse.sell", body="item_id + count",
                    module="store_policy", const="PATH_SALE"),
                Api("/v1/game/farm/factory/produce", "补货：能生产就生产", "write",
                    action="warehouse.restock", body="factory_id + item_id + times",
                    module="factory_lover", const="PATH_PRODUCE"),
                Api("/v1/game/farm/crops/plant", "补货：缺作物就补种", "write",
                    action="warehouse.restock", body="field_id + item_id",
                    module="plant_lover_crops", const="ENDPOINT_PATH")),
        storage="SQLite `farm_warehouse_item`（现有量）+ `item_policy`（逐物品策略）",
        judge="store_policy:plan_fill",
        notes="补货与出售是**两条通道**（`restock` / `sell`），同属 `GROUP_PRODUCE` 的只有补货；"
              "补货不排饲料厂（饲料归养殖页，避免两边各排一锅）。"
              "**页面拆成两页（2026-10-26）**：谷仓 `barn` 按来源分组（农田作物 / 果树花丛），"
              "货仓 `goods` 按「哪座厂产的」分组排序（工厂按建筑 id 升序 → 养殖 → 无配方）；"
              "策略与补货按钮只在谷仓页一处（同一份策略管两个仓）。",
        selftest="`python store_policy.py --selftest`（115 条）",
    ),
    # ---------------- 其他（2026-10-31：这几页随「其他」组一起下线，data 仍落盘）----------------
    Playbook(
        key="kitchen", name="厨房 · 餐厅", page="kitchen", group="其他",
        building="厨房产物 `kitchenProducts[]` + 餐厅（`msg_type=472` / 477）",
        data=(Seg(472, "kitchenProducts", "菜谱 / 制作状态 / 已有数量"),
              Seg(477, "canteen", "餐厅（上架菜品）")),
        storage="SQLite `farm_kitchen_product` + `farm_canteen_product`",
        notes="**纯只读**：厨房/餐厅目前没有自动化动作，页面只把菜谱与状态渲染出来。",
    ),
    Playbook(
        key="buildings", name="建筑", page="", group="其他",
        building="基础 / 甜蜜 / 甜蜜值建筑（`msg_type=2` 的三个数组）",
        data=(Seg(2, "base_buildings"), Seg(2, "sweetness_buildings"),
              Seg(2, "sweetbreak_buildings")),
        storage="SQLite `farm_building`",
        notes="**纯只读**：只展示坐标 / 建造状态 / 甜蜜值 / 皮肤，没有建造升级动作。"
              "（2026-10-31：页面随「其他」组下线，`farm_building` 仍照常落盘。）",
    ),
    Playbook(
        key="items", name="物品谱系", page="", group="其他",
        building="配置表（`data/catalog/farm_catalog_full.json`）",
        storage="`data/catalog/farm_catalog_full.json`（构建自游戏配置表）",
        notes="**纯只读**：来源链 × 用途（工厂 135 / 建造 100 / 商店活动 78 / 厨房 37 / 钓鱼 18），"
              "用于判断「这件货还能怎么来」，不参与任何发包。"
              "（2026-10-31：页面下线，`item_graph` 仍被补货/监控等判据使用。）",
        selftest="`python item_graph.py --selftest`（23 条）",
    ),
    Playbook(
        key="obstacles", name="障碍物 · 地形", page="", group="其他",
        building="障碍物 `obstacles[]`（`msg_type=2`）",
        data=(Seg(2, "obstacles", "每个障碍物：item_id / 坐标 / 血量状态"),),
        storage="SQLite `farm_obstacle`",
        notes="**纯只读**：只统计种类与数量（当前 353 个），没有清理动作。"
              "（2026-10-31：页面随「其他」组下线。）",
    ),
    Playbook(
        key="tasks", name="任务 · 活动 · 礼包", page="", group="其他",
        building="任务列表 `tasks[]`（`msg_type=83`）+ 礼包",
        data=(Seg(83, "tasks", "任务 / 活动 / 礼包条目"),),
        storage="SQLite `farm_task` / `farm_gift`",
        notes="**纯只读**：只列出来看，不自动领取（领任务奖励的接口没有复现）。"
              "（2026-10-31：页面随「其他」组下线。）",
    ),
)

PLAYBOOKS: tuple[Playbook, ...] = _CORE + _EXTRA

BY_KEY = {entry.key: entry for entry in PLAYBOOKS}


# --------------------------------------------------------------------------- 解析与校验

def resolve(spec: str):
    """`"模块:属性"` → 真对象（导入该模块并取属性）。"""
    module_name, _, attr = str(spec).partition(":")
    if not module_name or not attr:
        raise ValueError(f"不是 `模块:属性` 形式：{spec!r}")
    module = importlib.import_module(module_name)
    return getattr(module, attr)


def check_consistency() -> list[str]:
    """注册表 vs 代码的一致性 → 问题清单（空 = 全对）。"""
    problems: list[str] = []
    import accounts  # noqa: F401  （只为确保 import 顺序和运行时一致）
    import lover_actions as actions_mod
    import lover_lanes as lanes_mod

    try:
        import welove520 as ui
        page_ids = {pid for pid, _builder, _owns in ui.PAGE_BUILDERS}
    except Exception as error:  # noqa: BLE001 —— 没装 Qt 也不该让校验整体失败
        page_ids = set()
        problems.append(f"（跳过页面校验：{type(error).__name__}: {error}）")

    for entry in PLAYBOOKS:
        tag = f"[{entry.key}]"
        lanes = ([entry.lane] if entry.lane else []) + list(entry.extra_lanes)
        for lane in lanes:
            if lane not in lanes_mod.LANE_BY_KEY:
                problems.append(f"{tag} 通道 {lane!r} 不在 LANE_BY_KEY")
        if page_ids and entry.page and entry.page not in page_ids:
            problems.append(f"{tag} 页面 {entry.page!r} 不在 PAGE_BUILDERS")
        if not entry.data and not entry.storage:
            problems.append(f"{tag} 既没写数据段也没写落盘位置（纯查看页至少写一个）")
        if entry.judge:
            try:
                judge = resolve(entry.judge)
                if not callable(judge):
                    problems.append(f"{tag} judge={entry.judge!r} 不是可调用对象")
            except Exception as error:  # noqa: BLE001
                problems.append(f"{tag} judge 解析失败：{type(error).__name__}: {error}")
        if entry.errors_from:
            try:
                table = resolve(entry.errors_from)
                if not isinstance(table, dict):
                    problems.append(f"{tag} errors_from={entry.errors_from!r} 不是字典")
            except Exception as error:  # noqa: BLE001
                problems.append(f"{tag} errors_from 解析失败：{error}")
        for api in entry.reads + entry.writes:
            if api.mode == "write" and not api.action:
                problems.append(f"{tag} 写接口 {api.path} 没写 `action`（操作层 id）")
            if api.action and api.action not in actions_mod.ACTIONS_BY_ID:
                problems.append(f"{tag} 动作 {api.action!r} 不在 actions.ACTIONS")
            if api.module:
                try:
                    module = importlib.import_module(api.module)
                except Exception as error:  # noqa: BLE001
                    problems.append(f"{tag} 模块 {api.module!r} 导入失败：{error}")
                    continue
                source = Path(getattr(module, "__file__", "")).read_text(encoding="utf-8")
                if api.verify and api.path not in source:
                    problems.append(f"{tag} 路径 {api.path!r} 在 {api.module} 源码里找不到")
                if api.const:
                    actual = getattr(module, api.const, None)
                    if actual is None:
                        problems.append(f"{tag} 常量 {api.module}:{api.const} 不存在")
                    elif str(actual) != api.path:
                        problems.append(f"{tag} 常量 {api.module}:{api.const}={actual!r} "
                                        f"与 {api.path!r} 不一致")
    return problems


# --------------------------------------------------------------------------- 手册生成

def _states_md(states: tuple[tuple[str, dict], ...]) -> str:
    if not states:
        return "（无状态机）"
    lines = []
    for name, mapping in states:
        bits = "、".join(f"`{key}` = {value}" for key, value in mapping.items())
        lines.append(f"- **{name}**：{bits}")
    return "\n".join(lines)


def _api_md(apis: tuple[Api, ...], errors: dict | None) -> str:
    if not apis:
        return "（无）"
    lines = []
    for api in apis:
        head = f"- `{api.path}` — {api.label}"
        if api.action:
            head += f"（动作 `{api.action}`）"
        lines.append(head)
        if api.body:
            lines.append(f"  - 关键参数：{api.body}")
        if api.note:
            lines.append(f"  - ⚠ {api.note}")
    if errors:
        lines.append("")
        lines.append("常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：")
        lines.append("")
        lines.append("| result | 人话 |")
        lines.append("|---|---|")
        for code, text in sorted(errors.items()):
            lines.append(f"| {code} | {text} |")
    return "\n".join(lines)


def doc_for(entry: Playbook, *, lane=None) -> str:
    """一个玩法 → 一页 Markdown。"""
    import catalog as cat_mod
    errors = None
    if entry.errors_from:
        try:
            value = resolve(entry.errors_from)
            errors = value if isinstance(value, dict) else None
        except Exception:  # noqa: BLE001
            errors = None
    lines = [f"# {entry.name}", ""]
    lines.append(f"> 由 `playbook.py` 自动生成（手改会被覆盖）。"
                 f"判据只在 `{entry.judge}` 一处实现。")
    lines.append("")
    lanes = ([entry.lane] if entry.lane else []) + list(entry.extra_lanes)
    lines.append(f"- **入口 / 建筑**：{entry.building}")
    _names = tuple(one for one in (entry.page,) + tuple(entry.extra_pages) if one)
    _pages = "/".join(f"`{one}`" for one in _names) or "（这一页已下线）"
    lines.append(f"- **页面**：{_pages}（左侧导航）"
                 + (f" ｜ **通道**：{' / '.join('`' + one + '`' for one in lanes)}"
                    if lanes else " ｜ **通道**：无（手动按钮 / 取数时顺带同步）"))
    if entry.storage:
        lines.append(f"- **状态落在**：{entry.storage}")
    if entry.watch:
        lines.append(f"- **名单 / 策略**：{entry.watch}")
    lines.append("")
    lines.append("## 数据从哪来")
    lines.append("")
    if not entry.data:
        lines.append("- **不在农场全景里**：数据来自小程序链路 / 落盘的 `checkin_state.json`"
                     "（见下面「状态落在」）。")
    for seg in entry.data:
        key = f"`{seg.key}`" if seg.key else "（标量段）"
        meaning = cat_mod.MSG_TYPE_SEMANTIC.get(seg.msg_type, "")
        if meaning and meaning.lower() == str(seg.key).lower():
            meaning = ""                 # 语义名与字段名一样就不重复（warehouses —— warehouses）
        tail = "；".join(bit for bit in (meaning, seg.note) if bit)
        lines.append(f"- `msg_type={seg.msg_type}` {key}"
                     + (f" —— {tail}" if tail else ""))
    lines.append("")
    lines.append("## 状态怎么判")
    lines.append("")
    lines.append(_states_md(entry.states))
    lines.append("")
    if entry.judge:
        lines.append(f"判据函数：`{entry.judge}`（页面、通道探针、落盘同步都调它，不许各写一份）")
    else:
        lines.append("**纯只读展示**：这一页不做自动判定，只把报文/配置表渲染出来。")
    lines.append("")
    lines.append("## 怎么发包")
    lines.append("")
    lines.append("**只读**（不花资源、可随时调）：")
    lines.append("")
    lines.append(_api_md(entry.reads, None))
    lines.append("")
    lines.append("**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：")
    lines.append("")
    lines.append(_api_md(entry.writes, errors))
    lines.append("")
    lines.append("## 谁来调度、多久一次")
    lines.append("")
    if lane is not None:
        lines.append(f"- 间隔：`{lane.interval_ms / 1000:g}` 秒（条件满足时只守 "
                     f"`{lane.min_gap_ms / 1000:g}` 秒防抖）")
        cap_line = (f"`{lane.max_per_day}` 轮（兜底）" if lane.max_per_day > 0
                    else "不限（`0` = 一直跑）")
        lines.append(f"- 每日上限：{cap_line}")
        lines.append(f"- 互斥组：`{lane.group or '无'}`")
        lines.append(f"- 判据（人话）：{lane.trigger}")
        others = [one for one in entry.extra_lanes if one != entry.lane]
        for key in others:
            lines.append(f"- 另有通道 `{key}`（同一份数据、另一条流水线）")
    elif entry.lane:
        lines.append(f"- 通道 `{entry.lane}`")
    else:
        lines.append("- 无通道：只在手动点按钮、或「⟳ 获取最新数据」时顺带同步判据。")
    lines.append("")
    if entry.notes:
        lines.append("## 纪律 / 坑")
        lines.append("")
        lines.append(entry.notes)
        lines.append("")
    if entry.selftest:
        lines.append("## 自检")
        lines.append("")
        lines.append(entry.selftest)
        lines.append("")
    return "\n".join(lines)


def write_docs(outdir: str | Path | None = None) -> list[Path]:
    """生成索引 + 每玩法一页 → 返回写出的文件列表。"""
    import lover_lanes as lanes_mod

    folder = Path(outdir) if outdir else DOCS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    index = ["# 玩法手册（索引）", "",
             "> 由 `python playbook.py --docs` 从 `playbook.py` 生成。",
             "> 查「现在是怎么做的」看这里；查「哪天为什么这么改」看 "
             "[`docs/接口与签名.md`](../接口与签名.md)。",
             "> 查「这个 id 是什么 / 这个取值什么意思 / 请求头长什么样」看 "
             "[`docs/资料库/`](../资料库/README.md)（`python library.py`）。", ""]
    order = ("日常", "农场", "经营", "其他")
    for group in order:
        entries = [entry for entry in PLAYBOOKS if entry.group == group]
        if not entries:
            continue
        index += [f"## {group}", "",
                  "| 玩法 | 数据段 | 读 / 写 | 通道 | 页面 | 判据 |",
                  "|---|---|---|---|---|---|"]
        for entry in entries:
            # `msg_type=0` = 直连接口（神秘商店），不在全景里，不显示成「0」
            segs = "、".join(str(seg.msg_type) for seg in entry.data
                            if seg.msg_type) or "（非全景）"
            lanes = "/".join([entry.lane] + list(entry.extra_lanes)).strip("/") or "—"
            judge = f"`{entry.judge.split(':')[-1]}`" if entry.judge else "只读"
            index.append(f"| [{entry.name}]({entry.key}.md) | {segs} "
                         f"| {len(entry.reads)} / {len(entry.writes)} | `{lanes}` "
                         f"| `{entry.page}` | {judge} |")
        index.append("")
    index += ["", "## 三个消费者", "",
              "- **手册**：本目录（每玩法一页，含判据字段、接口、错误码、频率纪律）",
              "- **自检**：`python playbook.py --selftest` —— 通道/动作/判据/路径一致性",
              "- **人**：新增玩法先在 `playbook.py` 写一条，再补模块", ""]
    index_path = folder / "README.md"
    index_path.write_text("\n".join(index), encoding="utf-8")
    written.append(index_path)

    for entry in PLAYBOOKS:
        path = folder / f"{entry.key}.md"
        path.write_text(doc_for(entry, lane=lanes_mod.LANE_BY_KEY.get(entry.lane)),
                        encoding="utf-8")
        written.append(path)
    return written


# --------------------------------------------------------------------------- 自检 / 命令行

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    problems = check_consistency()
    hard = [item for item in problems if not item.startswith("（跳过")]
    check("注册表与代码一致（通道 / 页面 / 动作 / 判据 / 路径 / 常量）",
          not hard, "；".join(hard[:5]))
    check("关键玩法都在（火车 / 订单 / 鸟巢 / 市场 / 熊猫 / 小动物 / 农田 / 养殖 / 仓库）",
          {"train", "orders", "nest", "market", "panda", "npc",
           "fields", "yards", "warehouses"} <= set(BY_KEY),
          str(sorted(BY_KEY)))
    # 每一条通道都必须有归属（否则「自动化」页上那一条在手册里查不到）
    import lover_lanes as _lanes
    covered = {lane for entry in PLAYBOOKS
               for lane in ([entry.lane] if entry.lane else []) + list(entry.extra_lanes)}
    check("每条通道都有手册归属",
          set(_lanes.LANE_BY_KEY) <= covered,
          f"缺：{sorted(set(_lanes.LANE_BY_KEY) - covered)}")
    check("每个玩法都写了入口 + （数据段 或 落盘位置）",
          all(entry.building and (entry.data or entry.storage) for entry in PLAYBOOKS),
          str([entry.key for entry in PLAYBOOKS
               if not entry.building or not (entry.data or entry.storage)]))
    check("有判据的都写了「模块:函数」形式",
          all(":" in entry.judge for entry in PLAYBOOKS if entry.judge),
          str([entry.key for entry in PLAYBOOKS if entry.judge and ":" not in entry.judge]))
    check("每个写接口都带操作层动作 id（能真的发出去）",
          all(api.action for entry in PLAYBOOKS for api in entry.writes),
          str([(entry.key, api.path) for entry in PLAYBOOKS
               for api in entry.writes if not api.action]))
    check("判据能解析到真函数（纯只读页可以为空）",
          all(callable(resolve(entry.judge)) for entry in PLAYBOOKS if entry.judge))
    check("错误码表能解析（有 errors_from 的那几个）",
          all(isinstance(resolve(entry.errors_from), dict)
              for entry in PLAYBOOKS if entry.errors_from))

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        files = write_docs(tmp)
        check(f"生成索引 + 每玩法一页（共 {len(PLAYBOOKS) + 1} 个文件）",
              len(files) == len(PLAYBOOKS) + 1
              and all(path.is_file() and path.stat().st_size > 200 for path in files),
              str([path.name for path in files]))
        train_doc = (Path(tmp) / "train.md").read_text(encoding="utf-8")
        check("手册里写明判据函数与接口路径",
              "farm_train:segment_from_document" in train_doc
              and "/v1/game/farm/train/collect" in train_doc)
        check("手册里带上返回码表（来自代码 RESULT_NOTES）",
              "| result | 人话 |" in train_doc, train_doc[-200:])
        check("手册里写频率纪律（间隔 / 每日上限 / 互斥组）",
              "每日上限" in train_doc and "互斥组" in train_doc)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"playbook 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="玩法 / 建筑注册表（元数据 + 手册生成）")
    parser.add_argument("--docs", action="store_true", help="生成 docs/手册/")
    parser.add_argument("--out", type=Path, default=None, help="手册输出目录")
    parser.add_argument("--selftest", action="store_true", help="一致性自检")
    parser.add_argument("--problems", action="store_true", help="只打印一致性问题")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.problems:
        for item in check_consistency():
            print(("  ✗ " if not item.startswith("（跳过") else "  · ") + item)
        return 0
    if args.docs:
        files = write_docs(args.out)
        print(f"已生成 {len(files)} 个文件 → {files[0].parent}")
        for path in files:
            print(f"  ✓ {path.name}")
        return 0

    import lover_lanes as lanes_mod
    print(f"{'玩法':<12}{'数据段':<12}{'读':<4}{'写':<4}{'通道':<10}{'页面'}")
    for entry in PLAYBOOKS:
        lane = lanes_mod.LANE_BY_KEY.get(entry.lane)
        interval = f"{lane.interval_ms / 60000:g}分" if lane else "—"
        print(f"{entry.name:<12}"
              f"{('、'.join(str(seg.msg_type) for seg in entry.data if seg.msg_type) or '直连'):<12}"
              f"{len(entry.reads):<4}{len(entry.writes):<4}"
              f"{(('+'.join([entry.lane] + list(entry.extra_lanes)) or '—') + '/' + interval):<14}"
              f"{entry.page}")
    print("\n手册：python playbook.py --docs ｜ 一致性：python playbook.py --selftest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
