#!/usr/bin/env python3
"""农场「果园花圃」—— 果树（`fruit_trees`）/ 花丛（`flower_bushes`）/ 蜂箱（`beehives`）的状态 + 五个写动作。

接口逐字取自客户端 bundle（`D:/sweet auto/.tmp/main_index.js`，2026-10-20 复核）：

| 动作 | 接口 | body（客户端原样） | 客户端出处 |
|---|---|---|---|
| 收果 | `fruit/harvest` | `{tree_id, item_id:<**产物** item_id>}` | `TreeManager.APIHarvest` |
| 砍树 | `tree/clean` | `{id, item_id, rainbow_coin:0, clean_tree_new:1, cost_item_id:<工具>}` | `TreeManager.cut` |
| 复活树 | `tree/revive` | `{revive_farm_id, id}` | `TreeManager.reviveOwn` |
| 请好友救树 | `tree/requestRevive` | `{id}` | `TreeManager.reviveRequest` |
| 砍花丛 | `flowerbush/clean` | `{id, item_id, rainbow_coin:0, clean_tree_new:1, cost_item_id:<工具>}` | `BeehiveManager.cut` |
| 复活花丛 | `flowerbush/revive` | `{id, revive_farm_id}` | `BeehiveManager.flowerReviveOwn` |
| 请好友救花丛 | `flowerbush/requestRevive` | `{id}` | `BeehiveManager.flowerReviveRequest` |
| **收蜂糖** | `beehive/harvest` | `{beehive_id, item_id:211001}` | 抓包报文（2026-10-29，§90） |

蜂箱字段口径（`beehives` 段，2026-10-29 抓包逐字）
--------------------------------------------------
```json
{"id": 9236366803, "item_id": 107001, "x": 16, "y": 30, "rotate": 0, "level": 0,
 "collect_count": 100, "bee_count": 3, "time": 1745564773126, "build_status": 0}
```

| 字段 | 含义 |
|---|---|
| `collect_count` | **箱内存蜜**（本模块按「可收的蜜量」用） |
| `bee_count` | 箱里几只蜜蜂（配置 `capacity_min/max` = 1/3，本号满员 3） |
| `time` | 建箱时刻（绝对毫秒）—— **不是**产出计时锚点 |
| `build_status` | 0 = 建好可用 |

⚠ 蜂箱**没有** `produce_start_time` / `left_time` / `product_status` 三个字段（抓包里就没有），
所以**算不出倒计时**，页面只说「箱内有蜜多少」—— 不编一个假的成熟时刻。

可收判据（`hive_ready`）：**箱内蜜满 100**（`HIVE_FULL`）—— 用户 2026-10-29 原话
「要到 100 才能收」。手动 / 自动同一条判据，区别只在「谁来点」。

这条判据是撞出来的，两个坑都留下了证据：

```
① 本地快照说 100 → 真发 beehive/harvest → 20046「蜂蜜还不能收获」
② 被拒后刷最新全景 → 箱里其实是 50 → 再发仍是 20046
```

`collect_count=100` 那只蜂箱确实是满的，①被拒是因为**本地那份快照过期了**（真实 50），
拿旧数去收当然被拒。所以规矩是：**先保证数据是新的，再判满没满**。

* 被 20046 拒 → **立刻取一次最新全景**（1 条只读）再判：蜜量变了才重发一次（`_retried`
  防循环），没变就是真没满 → 记冷却（`HIVE_REFUSE_BACKOFF_MS`，30 分钟，蜜量一变作废）；
* 自动通道另有一道时效闸（`HIVE_STALE_MS`，10 分钟）：快照太旧就不拿它决定收不收。

蜂箱**没有** `produce_start_time` / `left_time` / `product_status`（抓包里就没有），
所以**算不出倒计时**，页面只说「箱内多少 / 还差多少」—— 不编一个假的成熟时刻。

⚠ **花丛没有「收获」**：花丛的 `collect_count` 是「还剩多少花蜜」，由蜜蜂搬进蜂箱；
真正能收的是蜂箱 —— 这一页对花丛只给「复活 / 请求复活 / 砍伐」，收蜜走蜂箱那一行。

状态从哪读
----------
不额外查询 —— 就在进农场那份 `/v1/game/farm/panorama` 里，`fruit_trees` /
`flower_bushes` / `beehives` 三段数组。库里对应 `farm_terrain` 表的 `kind` 列
（同表还存装饰 / 宠物屋 / 解锁块）。

果树字段口径（2026-10-30 按用户文档的六份抓包逐条校准）
--------------------------------------------------------------------------
| 字段 | 含义 |
|---|---|
| `collect_count` | **已经收了几次**（配置 `count`=3 次后枯萎；复活后还能再收第 4 次） |
| `count`（配置表） | 一轮能收几次（106001–106008 全部 = 3） |
| `produce_start_time` | 本次开始生长的**绝对时刻** |
| `left_time` | 相对**那次写入**的剩余量（拿它当倒计时会停格，见 2026-10-20 那次修） |
| `product_status` | 0 = 在产（`PRODUCE`/`DEFAULT` 同值）、1 = 已完成（`FINISH`） |
| `revive_count` | **这棵树被复活过几次**（0 = 没复活过；收满 3 次枯萎时**仍是 0**） |
| `revive_status` | 复活流程停在哪一步（0=没在流程里、1=已请好友、2=好友已帮待确认） |

生命周期（抓包逐字，一条都不能再改错）：

```
新种 / 收 1 次 / 收 2 次      revive_count=0  collect_count=0/1/2   还在长
收完 3 次 → 枯萎              revive_count=0  collect_count=3       待复活
复活成功 → 重新长第 4 次       revive_count=1  collect_count=3       又回到「还在长」
收完第 4 次 → 只能砍          revive_count=1  collect_count=4
```

⚠ `revive_count` 是「**复活过几次**」，**不是**枯萎标记 —— 枯萎时它是 0（用户抓包
「这是收了三次后枯萎的」原样），复活成功那一下才变 1。这条判据被读反过两回，
所以 `tree_withered` 只认一条式子：到达上限 = `count + (1 if revive_count>=1 else 0)`，
并配表驱动自检钉死。

`revive_status` 的四个值（`TreeManager.STATE_REVIVE`）：0 `CONFIRM`（没在复活流程）、
1 `REQUEST`（已请好友）、2 `RECEIVE`（等好友确认，只能送感谢信）、3 `DEFAULT`。
（抓包里健康树的原生值就是 0；0 / 3 都当「没在复活流程」处理。）

判据（`tree_withered` / `tree_can_revive`）：

```
枯萎   = collect_count >= count + (1 if revive_count>=1 else 0)
         或 revive_status == 2（好友已帮、待确认）
可复活 = 枯萎 且 revive_count == 0 且 status != 2
```

砍伐用哪件工具（客户端 `tryCut`，逐字）
--------------------------------------
1. **绑定园艺刀 901007** 是万能砍树工具，有货就先用它（不消耗买来的工具）；
2. 否则用配置 `material.id`（苹果树 = 901003 木锯，花丛 = 901001 铁铲）；
3. 再否则用它的绑定版 `material.id + 3`（901004 绑定铁铲 / 901006 绑定木锯）；
4. 都没有 → **一件都不发**，页面直接说「缺 1 件木锯」。

为什么这些动作**只能手动**
--------------------------
砍伐会永久少一棵树/一丛花（`tree/clean`/`flowerbush/clean`），复活会消耗一次性的复活机会。
自动化里一条都不发 —— 和熊猫雇佣（花彩虹币）同一个原则：不可逆的事必须人点头。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog as catalog_mod  # noqa: E402
import credentials  # noqa: E402
import lover_api  # noqa: E402

# ============================================================================
# 一、常量
# ============================================================================

PATH_TREE_HARVEST = "/v1/game/farm/fruit/harvest"
PATH_TREE_CLEAN = "/v1/game/farm/tree/clean"
PATH_TREE_REVIVE = "/v1/game/farm/tree/revive"
PATH_TREE_REQUEST = "/v1/game/farm/tree/requestRevive"
PATH_BUSH_CLEAN = "/v1/game/farm/flowerbush/clean"
PATH_BUSH_REVIVE = "/v1/game/farm/flowerbush/revive"
PATH_BUSH_REQUEST = "/v1/game/farm/flowerbush/requestRevive"
#: 收蜂糖（2026-10-29 抓包：`beehive_id=9236366803&item_id=211001`）
PATH_BEEHIVE_HARVEST = "/v1/game/farm/beehive/harvest"

KIND_TREE = "fruit_trees"
KIND_BUSH = "flower_bushes"
KIND_HIVE = "beehives"
#: 三种地形在界面上的点号前缀（`tree:` / `bush:` / `hive:`）
POINT_PREFIX = {KIND_TREE: "tree", KIND_BUSH: "bush", KIND_HIVE: "hive"}
KIND_LABELS = {KIND_TREE: "果树", KIND_BUSH: "花丛", KIND_HIVE: "蜂箱"}

OP_HARVEST = "harvest"
OP_REVIVE = "revive"
OP_REQUEST = "request"
OP_CLEAN = "clean"
OP_LABELS = {OP_HARVEST: "收获", OP_REVIVE: "复活", OP_REQUEST: "请求复活", OP_CLEAN: "砍伐"}

PATH_OF = {
    (KIND_TREE, OP_HARVEST): PATH_TREE_HARVEST,
    (KIND_TREE, OP_REVIVE): PATH_TREE_REVIVE,
    (KIND_TREE, OP_REQUEST): PATH_TREE_REQUEST,
    (KIND_TREE, OP_CLEAN): PATH_TREE_CLEAN,
    (KIND_BUSH, OP_REVIVE): PATH_BUSH_REVIVE,
    (KIND_BUSH, OP_REQUEST): PATH_BUSH_REQUEST,
    (KIND_BUSH, OP_CLEAN): PATH_BUSH_CLEAN,
    (KIND_HIVE, OP_HARVEST): PATH_BEEHIVE_HARVEST,
}

#: 绑定园艺刀：客户端里能砍**所有**树，有货优先用它
TOOL_GARDEN_KNIFE = 901007
#: 这三个工具都有「绑定版」（id + 3：901001→901004 铁铲 / 901002→901005 斧头 / 901003→901006 木锯）
TOOL_BOUND_BASE = frozenset({901001, 901002, 901003})

#: 复活状态（`TreeManager.STATE_REVIVE`）。2026-10-30 按用户最新抓包校准：
#: **健康树 / 新种树的原生值就是 0**（不是 3）—— 0 与 3 都当「没在复活流程」处理；
#: 只有 1（已请好友）/ 2（好友已帮、待确认）是流程进行中。
REVIVE_CONFIRM = 0
REVIVE_REQUEST = 1
REVIVE_RECEIVE = 2
REVIVE_DEFAULT = 3   # 客户端常量保留；判定与展示都不再把它当「默认态」

#: 花丛复活状态（`BeehiveManager.STATE_FLOWER`）—— 比树少一个 RECEIVE
FLOWER_DEFAULT = 0
FLOWER_REQUEST = 1
FLOWER_HELPED = 2

#: 花丛「满蜜」= 250（客户端 `FLOWER_MAX`，复活时直接置回 250）
BUSH_FULL = 250

#: 蜂箱「满箱」= 100（2026-10-29 实测：本号 9236366803 自建箱起恒为 100，且从没被收过）
HIVE_FULL = 100
#: 自动收的蜜量阈值 —— 与手动**同一条判据**（满箱 100）。留这个别名是给界面文案引用，
#: 真要调阈值只改这里（`hive_ready` 的缺省值仍是 `HIVE_FULL`）。
HIVE_AUTO_MIN_HONEY = HIVE_FULL
#: 被服务端拒（20046「蜂蜜还不能收获」）之后的冷却：`collect_count` 没变就不再试。
#: 为什么需要它：`collect_count>0` **不等于是可收**（实测过），拿它当判据会一直白跑。
HIVE_REFUSE_BACKOFF_MS = 30 * 60_000
#: `{蜂箱 id: (被拒时的 collect_count, 被拒时刻 ms)}` —— 进程内存，重启清零
_HIVE_REFUSED: dict[int, tuple[int, int]] = {}
#: 蜂箱判据的有效期：快照比这更旧就不拿它决定「收不收」（先去刷新）。
#: 2026-10-29 用户要求：「箱里没有 100 蜜，发生这种情况优先获取最新数据进行判断」。
HIVE_STALE_MS = 10 * 60_000

#: 服务端结果码 → 人话（只收已知的；真正的文案优先用响应里的 `error_msg`）
RESULT_NOTES = {
    4: "植物没有枯萎（服务端那边还没到枯竭点）",
    12: "植物不能再复活了（复活机会已用完）",
    20046: "蜂蜜还不能收获（服务端那边还没到点 —— 箱里有蜜 ≠ 可收，"
           "`beehives` 段没有「产蜜完成」的信号，本地判不出来）",
}

DEFAULT_TIMEOUT = 15.0
DEFAULT_DELAY = 1.2          # 连续发多条时的间隔（一拍一条，不背靠背）

#: 测试用的传输层垫片（自检里换成假函数，**绝不真发包**）
TRANSPORT = None
#: 测试用的「刷新最新全景」垫片（同上；`(store, kind) -> 行列表`）
REFRESH = None


# ============================================================================
# 二、小工具
# ============================================================================


def _now_ms() -> int:
    return int(time.time() * 1000)


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _s(value: object) -> str:
    return "—" if value is None or value == "" else str(value)


def fmt_duration(ms: object) -> str:
    """毫秒 → 「1 时 23 分」（>1 天就写「1 天 3 时」）。"""
    value = _int(ms) or 0
    if value <= 0:
        return "0 分"
    minutes = value // 60_000
    if minutes < 60:
        return f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 时 {minutes} 分"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 时"


def fmt_clock(ms: object) -> str:
    """绝对毫秒 → `MM-DD HH:MM`（None/≤0 写 `—`）。"""
    value = _int(ms) or 0
    if value <= 0:
        return "—"
    return datetime.fromtimestamp(value / 1000).strftime("%m-%d %H:%M")


def fmt_ago(ms: object) -> str:
    value = _int(ms) or 0
    if value <= 0:
        return "—"
    return fmt_duration(_now_ms() - value) + "前"


def item_name(item_id: object) -> str:
    return catalog_mod.get_catalog().name(item_id) or ""


def item_label(item_id: object) -> str:
    name = item_name(item_id)
    return f"{name}（{item_id}）" if name else f"{item_id}"


def config_of(item_id: object) -> dict:
    entry = catalog_mod.get_catalog().entry(item_id) or {}
    raw = entry.get("raw_config")
    return raw if isinstance(raw, dict) else {}


def product_id(item_id: object) -> int | None:
    """这棵树产什么（配置表 `product[0]`；花丛是 `null` → None）。"""
    products = config_of(item_id).get("product")
    if isinstance(products, list) and products:
        return _int(products[0])
    return None


def produce_span_ms(item_id: object) -> int | None:
    """产出周期（产物配置的 `time_produce` 秒 → 毫秒）。"""
    pid = product_id(item_id)
    if pid is None:
        return None
    seconds = _int(config_of(pid).get("time_produce"))
    return int(seconds) * 1000 if seconds else None


def yield_total(item_id: object) -> int | None:
    """一轮能收几次（配置表 `count`；苹果树 3）。"""
    value = _int(config_of(item_id).get("count"))
    return value if value and value > 0 else None


def material_of(item_id: object) -> tuple[int, int]:
    """砍伐要用什么工具 → `(item_id, 件数)`（缺配置时 `(0, 1)`）。"""
    material = config_of(item_id).get("material")
    if not isinstance(material, dict):
        return 0, 1
    return _int(material.get("id")) or 0, _int(material.get("count")) or 1


def tool_for(item_id: object, stock: dict[int, int] | None = None) -> dict:
    """砍这棵（丛）该用哪件工具 → `{"item_id", "need", "have", "ok"}`（与客户端同序）。"""
    stock = stock or {}
    need_id, need = material_of(item_id)
    have_knife = int(stock.get(TOOL_GARDEN_KNIFE) or 0)
    if have_knife >= need:
        return {"item_id": TOOL_GARDEN_KNIFE, "need": need, "have": have_knife, "ok": True}
    have = int(stock.get(need_id) or 0) if need_id else 0
    if need_id and have >= need:
        return {"item_id": need_id, "need": need, "have": have, "ok": True}
    if need_id in TOOL_BOUND_BASE:
        bound = need_id + 3
        have_bound = int(stock.get(bound) or 0)
        if have_bound >= need:
            return {"item_id": bound, "need": need, "have": have_bound, "ok": True}
    return {"item_id": need_id, "need": need, "have": have, "ok": False}


# ============================================================================
# 三、状态判定（与客户端 `checkState` 同口径）
# ============================================================================


def tree_withered(row: dict, total: int | None = None) -> bool:
    """这棵树枯了没（= 该复活 / 该砍）—— 判据**逐字**照 2026-10-30 用户文档的六份抓包：

    ```
    新种 / 收过 1 次 / 收过 2 次    revive_count=0  collect_count=0/1/2   ← 还在长
    收完 3 次（配置 count）→ 枯萎   revive_count=0  collect_count=3       ← 待复活
    复活成功 → 重新长第 4 次        revive_count=1  collect_count=3       ← 又回到「还在长」
    收完 4 次 → 只能砍             revive_count=1  collect_count=4
    ```

    ⚠ 只认这一条式子：到达上限的次数 = `count + (1 if revive_count>=1 else 0)`。
    `revive_count` 是「**复活过几次**」，不是枯萎标记 —— 收满 3 次枯萎时它仍是 **0**
    （用户抓包原样）；复活成功那一下才变 1；收满第 4 次时是 1。

    这条判定被读反过两回（2026-10-30 同一小时内来回折腾），所以写成表驱动自检钉死
    （见本文件 `--selftest` 的「抓包六态」）。别再凭直觉改。

    * `revive_status=2`（好友已帮、待确认）卡在复活流程里，也直接算枯；
    * `collect_count >= total+1` 兜底（复活过的树收够 4 次就是枯，无论 rc 有没有下发）。
    """
    total = total if total is not None else yield_total(row.get("item_id"))
    if not total:
        return False
    revive_count = _int(row.get("revive_count")) or 0
    status = (_int(row.get("revive_status")) or 0) \
        if row.get("revive_status") is not None else 0
    collect = _int(row.get("collect_count")) or 0
    if status == REVIVE_RECEIVE:
        return True
    # 复活过的树一生可收 4 次（3 + 1），没复活过的只能收 3 次
    return collect >= total + (1 if revive_count >= 1 else 0)


def tree_can_revive(row: dict, total: int | None = None) -> bool:
    """能不能自己复活 —— 复活是**一次性机会**：

    * 只有**没收过复活**的枯树（`revive_count==0`，即收满 3 次那一步）能自己复活；
    * 已经复活过的树不会再枯在 3 次，只会在第 4 次收满时枯 —— 那只能砍；
    * `revive_status==2`（好友已帮、待确认）只能送感谢信。
    """
    total = total if total is not None else yield_total(row.get("item_id"))
    if not total or not tree_withered(row, total):
        return False
    status = (_int(row.get("revive_status")) or 0) \
        if row.get("revive_status") is not None else 0
    if status == REVIVE_RECEIVE:
        return False
    return (_int(row.get("revive_count")) or 0) == 0


def tree_due_ms(row: dict, span: int | None = None) -> int | None:
    """本次成熟的**绝对时刻** = `produce_start_time` + 产出周期。"""
    span = span if span is not None else produce_span_ms(row.get("item_id"))
    start = _int(row.get("produce_start_time")) or 0
    if start > 0 and span:
        return start + int(span)
    return None


def bush_remaining(row: dict) -> int:
    return _int(row.get("collect_count")) or 0


def bush_withered(row: dict) -> bool:
    return bush_remaining(row) <= 0


def bush_can_revive(row: dict) -> bool:
    """花丛复活口径（`FlowerWidget.init`）：`revive_count==0` 且 `status ∈ {0, 1}`。"""
    if not bush_withered(row):
        return False
    revive_count = _int(row.get("revive_count")) or 0
    status = FLOWER_DEFAULT if row.get("revive_status") is None \
        else (_int(row.get("revive_status")) or 0)
    return revive_count == 0 and status in (FLOWER_DEFAULT, FLOWER_REQUEST)


# ---- 蜂箱 ----


def hive_product_id(item_id: object) -> int | None:
    """蜂箱产什么 —— 配置链两跳，别抄成一个常量。

    `107001 蜂箱 .animal_item_id` = **物种** `104010 蜜蜂`；
    `104010 蜜蜂 .animal_item_id` = **产物** `211001 蜂糖`。
    （同一个字段两个方向都用，见 `item_graph._animal_index`。）
    """
    species = _int(config_of(item_id).get("animal_item_id"))
    if species is None:
        return None
    return _int(config_of(species).get("animal_item_id"))


def hive_honey(row: dict) -> int:
    """箱内存蜜（`collect_count`；抓包里没有别的计量字段）。"""
    return max(0, _int(row.get("collect_count")) or 0)


def hive_bees(row: dict) -> int:
    """箱里有几只蜜蜂（`bee_count`）。"""
    return max(0, _int(row.get("bee_count")) or 0)


def hive_ready(row: dict, *, minimum: int | None = None) -> bool:
    """能不能收 —— **箱内蜜满 100**（用户 2026-10-29 确认：「要到 100 才能收」）。

    为什么不是「有蜜就能收」（我一开始就是这么写的，被服务端打回来）：
    箱里 50 蜜时 `beehive/harvest` 回 `20046 蜂蜜还不能收获`，满 100 才能收。
    抓包里那只蜂箱 `collect_count=100` 确实是满的 —— 第一次被拒是因为本地那份快照
    过期了（真实值 50），拿旧数去收当然被拒。
    """
    need = HIVE_FULL if minimum is None else max(1, int(minimum))
    return hive_honey(row) >= need


def note_hive_refusal(row: dict, *, at_ms: int | None = None) -> None:
    """记一笔「服务端说这只蜂箱还不能收」（20046）—— 自动通道靠它别再白跑。"""
    row_id = _int(row.get("id"))
    if row_id is None:
        return
    _HIVE_REFUSED[row_id] = (hive_honey(row), _now_ms() if at_ms is None else int(at_ms))


def hive_refused(row: dict, *, now_ms: int | None = None) -> tuple[int, int] | None:
    """这只蜂箱最近被拒过吗 → `(被拒时的蜜量, 还剩多少毫秒冷却)`；没有/已过期 → None。

    蜜量变了就作废（说明产蜜确实推进了，值得再试一次）。
    """
    row_id = _int(row.get("id"))
    if row_id is None:
        return None
    hit = _HIVE_REFUSED.get(row_id)
    if hit is None:
        return None
    count, at = hit
    if count != hive_honey(row):
        return None
    now = _now_ms() if now_ms is None else int(now_ms)
    left = HIVE_REFUSE_BACKOFF_MS - (now - at)
    return (count, left) if left > 0 else None


def hive_auto_ready(row: dict, *, now_ms: int | None = None) -> bool:
    """自动化口径：**满箱才收**（与手动同一条判据），且**刚被拒过就不再试**。

    手动和自动的唯一区别是「谁来点」：判据都是 `collect_count >= 100`。
    冷却只为防「拿过期/未到的数反复白跑」，不改变可收条件。
    """
    if hive_refused(row, now_ms=now_ms) is not None:
        return False
    return hive_ready(row)


def view(row: dict, kind: str, *, now_ms: int | None = None,
         stock: dict[int, int] | None = None) -> dict:
    """一行地形 → 展示/判定用的扁平结构（页面与动作共用这一份口径）。"""
    now = _now_ms() if now_ms is None else int(now_ms)
    item_id = _int(row.get("item_id")) or 0
    row_id = _int(row.get("id"))
    out = {
        "kind": kind, "kind_label": KIND_LABELS.get(kind, kind),
        "id": row_id, "item_id": item_id,
        "name": item_name(item_id) or f"{item_id}（配置表没有名字）",
        "x": _int(row.get("x")), "y": _int(row.get("y")),
        "point": f"{POINT_PREFIX.get(kind, 'bush')}:{row_id}",
        "raw": dict(row),
    }
    if kind == KIND_TREE:
        total = yield_total(item_id)
        collect = _int(row.get("collect_count")) or 0
        span = produce_span_ms(item_id)
        due = tree_due_ms(row, span)
        left = _int(row.get("left_time"))
        status = _int(row.get("product_status")) or 0
        withered = tree_withered(row, total)
        ripe = (not withered) and (
            status == 1 or (left is not None and left <= 0) or (due is not None and due <= now))
        out.update({
            "collect_count": collect, "yield_total": total, "span_ms": span,
            "due_ms": due, "left_time": left, "product_status": status,
            "revive_count": _int(row.get("revive_count")) or 0,
            # 2026-10-30 抓包：新种的健康树 `revive_status=0` —— 0 就是「没在复活流程」，
            # 不再拿 STATE_REVIVE.DEFAULT=3 当默认（缺字段也按 0 算，判定等价）。
            "revive_status": (_int(row.get("revive_status")) or 0),
            "product_id": product_id(item_id),
            "withered": withered, "ripe": ripe,
            "can_harvest": ripe, "can_revive": tree_can_revive(row, total),
            # 请好友复活只对「还能复活」的枯树有意义（收满 4 次的那棵求了也白求）
            "can_request": withered and tree_can_revive(row, total)
                           and (_int(row.get("revive_status")) or 0) != REVIVE_REQUEST,
            "can_clean": True,
            "tool": tool_for(item_id, stock),
            # 总共可收几次 = 配置 count + 复活后多给的那 1 次（苹果树 3 + 1 = 4）
            "collect_cap": (total + 1) if total else None,
        })
        remaining = None if due is None else due - now
        if withered:
            status_code = out["revive_status"]
            if out["can_revive"]:
                text = ("枯萎 · 待复活（已请好友，等好心人）"
                        if status_code == REVIVE_REQUEST
                        else "枯萎 · 待复活（复活后还能再收 1 次）")
                tone = "warn"
            elif status_code == REVIVE_RECEIVE:
                text, tone = "枯萎 · 好友已复活（待确认，只能送感谢信）", "warn"
            else:
                text, tone = "已收满 4 次 · 只能砍伐", "err"
        elif ripe:
            text = "可收（已成熟）"
            if due is not None and due <= now:
                text = f"可收（{fmt_clock(due)} 已到点）"
            tone = "ok"
        elif remaining is not None:
            text = f"生长中 · 还剩 {fmt_duration(remaining)}（{fmt_clock(due)} 熟）"
            tone = "info"
        else:
            text = ("生长中 · 没有锚点（缺 produce_start_time / 配置时长）"
                    if left and left > 0 else "状态未知（本段没给 left_time）")
            tone = "idle"
        out.update({"state_text": text, "tone": tone,
                    "summary": f"已收 {collect}/{(total or 0) + 1} 次"
                               if total else f"已收 {collect} 次"})
        return out

    # ---- 蜂箱：collect_count 是「箱内存蜜」，有蜜就能收（蜂糖） ----
    if kind == KIND_HIVE:
        honey = hive_honey(row)
        bees = hive_bees(row)
        ready = hive_ready(row)
        refused = hive_refused(row, now_ms=now)
        out.update({
            "honey": honey, "hive_full": HIVE_FULL, "bees": bees,
            "product_id": hive_product_id(item_id),
            "last_collect_time": _int(row.get("last_collect_time")),
            "build_status": _int(row.get("build_status")),
            "withered": False, "ripe": ready,
            "can_harvest": ready, "can_revive": False,
            "can_request": False, "can_clean": False,
            "auto_ready": hive_auto_ready(row, now_ms=now),
            "refused_ms_left": refused[1] if refused else 0,
        })
        if refused:
            text = (f"满箱 {honey}/{HIVE_FULL} · 服务端说还不能收"
                    f"（{fmt_duration(refused[1])}后再试）")
            tone = "warn"
        elif ready:
            text = f"可收：箱内 {honey}/{HIVE_FULL} 蜜（{bees} 只蜜蜂）"
            tone = "ok"
        else:
            miss = max(0, HIVE_FULL - honey)
            text = (f"攒蜜中：箱内 {honey}/{HIVE_FULL}（还差 {miss}）· {bees} 只蜜蜂"
                    if bees else f"攒蜜中：箱内 {honey}/{HIVE_FULL}（箱里没蜜蜂，涨不动了）")
            tone = "info" if honey else "idle"
        out.update({"state_text": text, "tone": tone,
                    "summary": f"箱内 {honey}/{HIVE_FULL} 蜜 ｜ {bees} 只蜜蜂"})
        return out

    # ---- 花丛：collect_count 是「还剩多少花蜜」，0 = 枯竭 ----
    remaining = bush_remaining(row)
    withered = bush_withered(row)
    out.update({
        "collect_count": remaining, "bush_full": BUSH_FULL,
        "revive_count": _int(row.get("revive_count")) or 0,
        "revive_status": (FLOWER_DEFAULT if row.get("revive_status") is None
                          else (_int(row.get("revive_status")) or 0)),
        "last_collect_time": _int(row.get("last_collect_time")),
        "withered": withered, "ripe": False,
        "can_harvest": False, "can_revive": bush_can_revive(row),
        "can_request": withered and (_int(row.get("revive_count")) or 0) == 0
                       and (_int(row.get("revive_status")) or 0) != FLOWER_REQUEST,
        "can_clean": True,
        "tool": tool_for(item_id, stock),
    })
    if withered:
        if out["can_revive"]:
            text, tone = "枯竭 · 可复活", "warn"
        elif out["revive_status"] == FLOWER_REQUEST:
            text, tone = "枯竭 · 已请好友复活（等好心人）", "warn"
        else:
            text, tone = "枯竭 · 复活机会已用完（只能砍）", "err"
    else:
        text = f"有花蜜 {remaining}/{BUSH_FULL}（蜜蜂在采）"
        tone = "ok" if remaining >= BUSH_FULL // 2 else "info"
    out.update({"state_text": text, "tone": tone,
                "summary": f"上次采集 {fmt_clock(out['last_collect_time'])}"})
    return out


def views(kind: str, rows: list[dict], *, now_ms: int | None = None,
          stock: dict[int, int] | None = None) -> list[dict]:
    now = _now_ms() if now_ms is None else int(now_ms)
    out = [view(row, kind, now_ms=now, stock=stock) for row in rows
           if isinstance(row, dict) and _int(row.get("id")) is not None]
    out.sort(key=lambda one: (one["item_id"], one["y"] or 0, one["x"] or 0, one["id"] or 0))
    return out


def point_of(kind: str, row_id: object) -> str:
    return f"{POINT_PREFIX.get(kind, 'bush')}:{row_id}"


def parse_point(text: object) -> tuple[str, int] | None:
    """`tree:9467803654` / `bush:9465…` / `hive:9236366803` → `(kind, id)`；认不出返回 None。"""
    raw = str(text or "").strip()
    if ":" not in raw:
        return None
    head, _, tail = raw.partition(":")
    kind = {KIND_TREE: KIND_TREE, "tree": KIND_TREE,
            KIND_BUSH: KIND_BUSH, "bush": KIND_BUSH,
            KIND_HIVE: KIND_HIVE, "hive": KIND_HIVE}.get(head.strip().lower())
    row_id = _int(tail.strip())
    if kind is None or row_id is None:
        return None
    return kind, row_id


# ============================================================================
# 四、计划（这一步到底发什么 / 能不能发）
# ============================================================================


def plan(op: str, kind: str, row: dict, *, now_ms: int | None = None,
         stock: dict[int, int] | None = None, farm_id: str | int | None = None) -> dict:
    """一次动作 → `{"ok", "path", "params", "label"}` 或 `{"ok": False, "why"}`。"""
    info = view(row, kind, now_ms=now_ms, stock=stock)
    head = head_of(info)
    if kind == KIND_HIVE and op != OP_HARVEST:
        return {"ok": False, "why": "蜂箱只有「收蜂糖」一个动作"
                                    "（没有复活 / 砍伐 —— 花蜜长在花丛上，蜂箱只是个箱子）",
                "info": info}
    if op == OP_HARVEST:
        if kind == KIND_HIVE:
            if not info["can_harvest"]:
                return {"ok": False,
                        "why": f"还没满箱（{info['state_text']}）—— 蜂箱要攒到 "
                               f"{HIVE_FULL} 才能收（用户 2026-10-29 确认）",
                        "info": info}
            pid = info["product_id"]
            if not pid:
                return {"ok": False,
                        "why": "配置表里蜂箱没指向任何产物（107001 → 104010 蜜蜂 → ?）"
                               "—— 不敢乱填 item_id",
                        "info": info}
            return {"ok": True, "path": PATH_BEEHIVE_HARVEST, "info": info,
                    "params": {"beehive_id": info["id"], "item_id": pid},
                    "label": f"收蜂糖 {head} → {item_label(pid)}",
                    "expect": f"收走箱内 {info['honey']} 蜜（收完箱清空，蜜蜂重新往里搬）。"
                              "⚠ 箱里有蜜**不等于**服务端认为能收：可能回 "
                              "`20046 蜂蜜还不能收获`（本地没有「产蜜完成」的信号可判）"}
        if kind != KIND_TREE:
            return {"ok": False, "why": "花丛没有「收获」：花蜜是蜜蜂搬进蜂箱的"
                                        "（收蜂蜜在蜂箱上，`beehive/harvest`）",
                    "info": info}
        if not info["can_harvest"]:
            return {"ok": False, "why": f"还没熟（{info['state_text']}）—— 不收", "info": info}
        pid = info["product_id"]
        if not pid:
            return {"ok": False, "why": "配置表里这棵树没有 product，不知道该交什么 item_id",
                    "info": info}
        return {"ok": True, "path": PATH_TREE_HARVEST, "info": info,
                "params": {"tree_id": info["id"], "item_id": pid},
                "label": f"收获 {head} → {item_label(pid)}",
                "expect": f"收货 1 次（已收 {info['collect_count']}/{_s(info['yield_total'])}）"}
    if op == OP_REVIVE:
        if not info["can_revive"]:
            return {"ok": False, "why": f"不能复活（{info['state_text']}）", "info": info}
        if not farm_id:
            return {"ok": False, "why": "读不到自己的 farm_id（快照里没有）—— 不敢乱填 revive_farm_id",
                    "info": info}
        path = PATH_TREE_REVIVE if kind == KIND_TREE else PATH_BUSH_REVIVE
        return {"ok": True, "path": path, "info": info,
                "params": {"revive_farm_id": str(farm_id), "id": info["id"]},
                "label": f"复活 {head}（用自己的复活机会）",
                "expect": "复活后重新开始产出；复活机会会被消耗"}
    if op == OP_REQUEST:
        if not info["withered"]:
            return {"ok": False, "why": f"没枯萎，不用求助（{info['state_text']}）", "info": info}
        if not info["can_request"]:
            return {"ok": False, "why": "已经请过好友了（或这棵不能再复活）—— 不重复发",
                    "info": info}
        path = PATH_TREE_REQUEST if kind == KIND_TREE else PATH_BUSH_REQUEST
        return {"ok": True, "path": path, "info": info,
                "params": {"id": info["id"]},
                "label": f"请好友复活 {head}",
                "expect": "好友农场里会出现「可复活」标记；不消耗自己的复活机会"}
    if op == OP_CLEAN:
        tool = info["tool"]
        if not tool.get("ok"):
            need_name = item_label(tool["item_id"]) if tool.get("item_id") else "砍伐工具"
            return {"ok": False,
                    "why": f"缺工具：要 {_s(tool.get('need'))} 件 {need_name}"
                           f"（现有 {_s(tool.get('have'))}）—— 一件都不发",
                    "info": info}
        path = PATH_TREE_CLEAN if kind == KIND_TREE else PATH_BUSH_CLEAN
        return {"ok": True, "path": path, "info": info,
                "params": {"id": info["id"], "item_id": info["item_id"], "rainbow_coin": 0,
                           "clean_tree_new": 1, "cost_item_id": tool["item_id"]},
                "label": f"砍掉 {head}（消耗 {tool['need']} 件 {item_label(tool['item_id'])}）",
                "expect": "**不可逆**：这棵/丛从农场里消失，要重新种"}
    return {"ok": False, "why": f"不认识的动作：{op}", "info": info}


def preview_request(op: str, kind: str, row: dict, token: str | None = None, *,
                    fv: str | int | None = None, now_ms: int | None = None,
                    stock: dict[int, int] | None = None,
                    farm_id: str | int | None = None, ts: int | None = None) -> dict:
    """造一条「执行时会发的那条请求」（**不发包**，签名真算）。"""
    planned = plan(op, kind, row, now_ms=now_ms, stock=stock, farm_id=farm_id)
    if not planned.get("ok"):
        raise SystemExit(planned.get("why") or "这一步不能发")
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    path = planned["path"]
    body, params, used_ts = lover_api.build_signed_body(path, planned["params"], token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"{planned['label']}  ts={used_ts}", "ts": used_ts,
            "path": path, "params": planned["params"], "body": body,
            "request_text": lover_api.build_request_text(path, body.replace(token, masked)),
            "signing": lover_api.signing_payload(path, params).replace(token, masked)}


# ============================================================================
# 五、执行（一条动作 = 最多一条写请求）
# ============================================================================


def _send(path: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(path, body, timeout=timeout, use_proxy=use_proxy)


def _hive_refresh(store, token, fv, timeout, use_proxy) -> tuple[list[dict], str]:
    """取一次最新全景（**1 条只读**）→ `(新的蜂箱行, 一句人话)`；失败不抛。

    只在「服务端说蜂蜜还不能收」时调用 —— 因为那时**最可能的原因是本地快照过期**
    （2026-10-29 用户原话：「现在箱里没有 100 蜜，发生这种情况优先获取最新数据进行判断」）。
    走的是与点「⟳ 获取最新数据」同一个函数（`lover_fetch.fetch` + 入库）。
    """
    if REFRESH is not None:                      # 自检垫片：绝不真发包
        try:
            return list(REFRESH(store, KIND_HIVE) or []), "已取最新全景（自检垫片）"
        except Exception as error:               # noqa: BLE001
            return [], f"刷新最新数据失败（{type(error).__name__}: {error}）"
    try:
        rows = rows_of(store, KIND_HIVE, refresh=True, token=token, fv=fv,
                       timeout=timeout, use_proxy=use_proxy)
    except SystemExit as error:
        return [], f"刷新最新数据失败（{error}）"
    except Exception as error:                   # noqa: BLE001 —— 刷新失败不该吞掉原始错误
        return [], f"刷新最新数据失败（{type(error).__name__}: {error}）"
    return rows, f"已取最新全景（{len(rows)} 只蜂箱）"


def _messages_of(doc: object) -> list[dict]:
    if not isinstance(doc, dict):
        return []
    messages = doc.get("messages")
    return [m for m in messages or [] if isinstance(m, dict)] if isinstance(messages, list) else []


def mirror(store, op: str, kind: str, row: dict, *, at_ms: int | None = None,
           endpoint: str = "") -> str:
    """**服务端受理之后**才把本地那行改成新状态（客户端受理后也是这么改的）。

    * 收获：`collect_count+1`、`produce_start_time=now`（**不动 `revive_count`** ——
      枯萎是 `collect_count >= count` 判出来的，服务端在枯萎时也没改这个字段）
    * 复活：树 `revive_count=1 / status=CONFIRM / collect_count 不动（保持 3）/ 重新开始产`；
      花丛 `revive_count=1 / status=DEFAULT / collect_count=250`
    * 请求复活：`revive_status=REQUEST`
    * 砍伐：**删行**（服务端那边已经没有了，留个标记就是脏数据）
    """
    if store is None:
        return "没有数据库，未回写"
    row_id = _int(row.get("id"))
    if row_id is None:
        return "这一行没有 id，未回写"
    at = _now_ms() if at_ms is None else int(at_ms)
    key = {"kind": kind, "id": row_id}
    try:
        if op == OP_CLEAN:
            store.drop_row("farm_terrain", key, endpoint=endpoint,
                           note=f"{KIND_LABELS.get(kind, kind)}砍伐（服务端已受理）")
            return "已从库里删掉这一行"
        changes: dict = {}
        if op == OP_HARVEST and kind == KIND_HIVE:
            # 收走箱内蜜：清空 + 记下收蜜时刻（下次判据看它，避免「同一箱反复发」）
            changes = {"collect_count": 0, "last_collect_time": at}
            store.update_row("farm_terrain", key, changes, endpoint=endpoint,
                             note="蜂箱收蜂糖（服务端已受理）")
            return "箱内存蜜 → 0（已收走）"
        if op == OP_HARVEST:
            span = produce_span_ms(row.get("item_id"))
            total = yield_total(row.get("item_id"))
            collect = (_int(row.get("collect_count")) or 0) + 1
            changes = {"collect_count": collect, "produce_start_time": at,
                       "product_status": 0}
            if span:
                changes["left_time"] = span
            # 收满 3 次**不动 `revive_count`**（文档抓包：枯萎时它还是 0）——
            # 枯萎由 `collect_count >= count` 自己判出来，不需要额外打标记。
            store.update_row("farm_terrain", key, changes, endpoint=endpoint,
                             note="果树收获（服务端已受理）")
            cap = (total or 0) + (1 if (_int(row.get("revive_count")) or 0) >= 1 else 0)
            return f"collect_count → {collect}" + (
                "（这一轮收满，转枯萎待复活）"
                if total and collect >= cap and (_int(row.get("revive_count")) or 0) == 0
                else "")
        if op == OP_REVIVE:
            if kind == KIND_TREE:
                # 复活成功 = `revive_count` 1（这棵树被复活过），`collect_count`
                # **保持 3**（文档抓包：复活后仍是 3，只是重新开始长第 4 次）——
                # 判据靠 rc=1 把上限抬到 4，所以这棵树这时是「还在长」，不是「枯萎」。
                span = produce_span_ms(row.get("item_id"))
                changes = {"revive_count": 1, "revive_status": REVIVE_CONFIRM,
                           "produce_start_time": at, "product_status": 0}
                if span:
                    changes["left_time"] = span
            else:
                changes = {"revive_count": 1, "revive_status": FLOWER_DEFAULT,
                           "collect_count": BUSH_FULL}
            store.update_row("farm_terrain", key, changes, endpoint=endpoint,
                             note=f"{KIND_LABELS.get(kind, kind)}复活（服务端已受理）")
            return "复活已回写"
        if op == OP_REQUEST:
            changes = {"revive_status": REVIVE_REQUEST if kind == KIND_TREE else FLOWER_REQUEST}
            if kind == KIND_BUSH:
                changes["revive_count"] = 0
            store.update_row("farm_terrain", key, changes, endpoint=endpoint,
                             note=f"{KIND_LABELS.get(kind, kind)}请求好友复活")
            return "已标记「等好友」"
    except SystemExit as error:            # update_row 找不到行会 SystemExit
        return f"回写失败：{error}"
    except Exception as error:             # noqa: BLE001 —— 回写失败不影响「请求已发出」
        return f"回写失败：{type(error).__name__}: {error}"
    return "没有变化"


def run(store, op: str, kind: str, row: dict, token: str | None = None, *,
        fv: str | int | None = None, now_ms: int | None = None,
        stock: dict[int, int] | None = None, farm_id: str | int | None = None,
        timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
        at_ms: int | None = None, _retried: bool = False) -> dict:
    """执行一条动作：`plan → 签名 → 发一次 → 判 result → 回写`。

    正常路径**不重试**。唯一的例外是蜂箱：服务端回 `20046 蜂蜜还不能收获` 时，
    先刷一次最新全景（1 条只读）再判 —— 蜜量变了才重发一次（`_retried` 防循环），
    没变就退避（见 `note_hive_refusal` / `hive_auto_ready`）。
    """
    planned = plan(op, kind, row, now_ms=now_ms, stock=stock, farm_id=farm_id)
    base = {"op": op, "kind": kind, "kind_label": KIND_LABELS.get(kind, kind),
            "id": _int(row.get("id")), "item_id": _int(row.get("item_id")),
            "info": planned.get("info") or view(row, kind, now_ms=now_ms, stock=stock)}
    if not planned.get("ok"):
        return {**base, "status": "skipped", "message": planned.get("why") or "不能发",
                "src": "local"}
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    path = planned["path"]
    used_ts = 0
    try:
        body, _params, used_ts = lover_api.build_signed_body(path, planned["params"], token, fv)
        status, text = _send(path, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                       # noqa: BLE001 —— 网络层什么都可能抛
        return {**base, "status": "error", "path": path, "ts": used_ts,
                "message": f"网络错误：{type(error).__name__}: {error}", "src": "network"}
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return {**base, "status": "error", "path": path, "ts": used_ts,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}", "src": "protocol"}
    code = doc.get("result") if isinstance(doc, dict) else None
    note = str((doc or {}).get("error_msg") or "") if isinstance(doc, dict) else ""
    out = {**base, "path": path, "ts": used_ts, "http": status, "code": code,
           "messages": len(_messages_of(doc)), "label": planned["label"]}
    if status != 200 or code != 1:
        why = note or RESULT_NOTES.get(code if isinstance(code, int) else -1, "")
        message = (f"未被受理（HTTP {status} result={_s(code)}"
                   + (f"：{why}）" if why else "）"))
        failed = {**out, "status": "error", "src": "server", "message": message}
        if kind == KIND_HIVE and code == 20046:
            note_hive_refusal(row, at_ms=at_ms)
            # 2026-10-29 用户要求：这种情况**优先取最新数据再判**。
            # 本地这份 `farm_terrain` 很可能是旧快照（箱里早不是那个数了），所以先刷
            # 一次全景（1 条只读），拿新值重判：
            #   * 蜜量变了 → 值得再发一次（最多一次，`_retried` 防循环）；
            #   * 蜜量没变 → 服务端那边确实还没到点，记冷却、不再骚扰。
            fresh, fresh_note = _hive_refresh(store, token, fv, timeout, use_proxy)
            current = next((one for one in fresh
                            if _int(one.get("id")) == _int(row.get("id"))), None)
            honey_now = hive_honey(current) if current is not None else None
            tried = hive_honey(row)
            failed.update({"refreshed": fresh_note, "honey_tried": tried,
                           "honey_now": honey_now})
            if honey_now is not None and honey_now != tried:
                # 「我们依据的值」和「服务端真实值」不一致 —— 记进偏差台账（界面上有面板）。
                # 这条不是错误日志，而是**判据有没有前提问题的证据**：同一动作反复出现，
                # 说明判据拿错了字段/该提高新鲜度阈值。
                try:
                    import lover_drift
                    lover_drift.record(
                        store, action="farm.hive.harvest", table="farm_terrain",
                        key={"kind": KIND_HIVE, "id": _int(row.get("id"))},
                        field="collect_count", local=tried, server=honey_now,
                        code=code, note=f"{fresh_note}：本地 {tried} → 服务端 {honey_now}")
                except Exception:  # noqa: BLE001 —— 记账失败不影响本次结论
                    pass
            if current is not None and not _retried:
                if honey_now and honey_now != tried:
                    again = run(store, op, kind, current, token, fv=fv, now_ms=now_ms,
                                stock=stock, farm_id=farm_id, timeout=timeout,
                                use_proxy=use_proxy, at_ms=at_ms, _retried=True)
                    again["refreshed"] = fresh_note
                    again["retried_after_refresh"] = True
                    return again
                if not honey_now:
                    failed["message"] = (
                        f"{message}｜{fresh_note}：**箱里现在没蜜了**"
                        f"（本地快照显示 {tried}，是旧的）—— 不再发写请求")
                    return failed
            failed["message"] = (
                f"{message}｜{fresh_note}：箱内 "
                f"{honey_now if honey_now is not None else '?'} 蜜（与刚才要收的值一样）"
                "—— 不是快照过期，是服务端那边还没到点")
        return failed
    out["writeback"] = mirror(store, op, kind, row, at_ms=at_ms, endpoint=path)
    return {**out, "status": "ok", "src": "server",
            "message": note or f"{OP_LABELS.get(op, op)}已受理"}


def run_many(store, op: str, kind: str, rows: list[dict], token: str | None = None, *,
             fv: str | int | None = None, stock: dict[int, int] | None = None,
             farm_id: str | int | None = None, limit: int = 0,
             timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
             delay: float = DEFAULT_DELAY, sink=None, now_ms: int | None = None) -> dict:
    """对多行**依次**执行同一动作：一条一条发，**第一次失败就停**（不重试、不并行）。

    `limit` **0 = 不限**（2026-10-20：收获不设轮次上限，传进来的都发）；>0 时才截断。

    `now_ms` 一路传进 `run()`：自检里钉死时钟用（2026-10-29 修 —— 原来是每行各取
    真实时钟，而自检的行是按固定 now 造的，真实日期一过那个锚点「没熟」就变成「熟」，
    断言随机红）。
    """
    done: list[dict] = []
    if int(limit) > 0:
        rows = rows[:int(limit)]
    for index, row in enumerate(rows, 1):
        result = run(store, op, kind, row, token, fv=fv, stock=stock,
                     farm_id=farm_id, timeout=timeout, use_proxy=use_proxy,
                     now_ms=now_ms)
        done.append(result)
        if sink is not None:
            try:
                sink(f"[{index}/{len(rows)}] {result.get('label') or result.get('id')} → "
                     f"{result.get('status')}：{result.get('message')}")
            except Exception:                         # noqa: BLE001
                pass
        if result.get("status") in ("error", "skipped"):
            break
        if index < len(rows) and delay:
            time.sleep(delay)
    ok = [one for one in done if one.get("status") == "ok"]
    return {"rows": done, "sent": len(ok), "status": "ok" if ok else "skipped",
            "stop": done[-1].get("status") if done else "skipped"}


# ============================================================================
# 六、从库里取行
# ============================================================================


def rows_of(store, kind: str, *, refresh: bool = False, token: str | None = None,
            fv: str | int | None = None, timeout: float = DEFAULT_TIMEOUT,
            use_proxy: bool = False) -> list[dict]:
    """库里的地形行（`refresh=True` 时先发一次 panorama 取最新并入库）。"""
    if refresh:
        import lover_fetch

        result = lover_fetch.fetch(token=token, fv=fv, timeout=timeout,
                                   use_proxy=use_proxy, pace_reason="script", force=True)
        if not result.ok:
            raise SystemExit(f"✗ 刷新最新数据失败（{result.error}）—— 已中止，没发写请求")
        if store is not None:
            meta = {"size": result.size, "status": f"HTTP {result.status}", "date": "",
                    "request": (result.request_text or "").split("\n", 1)[0].strip()}
            store.save_snapshot(result.doc, meta, source=str(result.response_path or ""),
                                kind="fetch")
    if store is None:
        return []
    return [row for row in store.table_rows("farm_terrain")
            if str(row.get("kind")) == kind]


def farm_id_of(store, doc: object = None) -> str:
    """自己的 farm_id（`revive_farm_id` 要它）—— **按 2026-10-30 复活传错的教训重写**。

    ⚠ `official_farm_id`（`msg_type=2` 全景段）**不是**农场 ID：那是另一套编号
    （985100000000002），复活请求带它服务端不认。真农场 ID 是段里那个 `farm_id`
    键（船运 38 / 进场 127 / 收获响应 102 都带，2026-10-30 文档抓包：
    `revive_farm_id=985100000000003` = 收获响应里的 `farm_id`）。取值优先级：

    1. 库 `raw_scalar` 里的段级 `farm_id`（任何段带的都算，都是同一个值）；
    2. 手里 doc 的段级 `farm_id`；
    3. 库快照列兜底（新快照的 `summarize_doc` 已改成存真值；老快照退而求其次）。
    """
    if store is not None:
        for seg in store.scalars().values():
            value = seg.get("farm_id")
            if value:
                return str(value)
        snap = store.current_snapshot() or {}
        value = snap.get("farm_id") or snap.get("official_farm_id")
        if value:
            return str(value)
    if doc is not None:
        for message in _messages_of(doc):
            value = message.get("farm_id")
            if value:
                return str(value)
        for message in _messages_of(doc):
            value = message.get("official_farm_id")
            if value:
                return str(value)
    return ""


def stock_of(store) -> dict[int, int]:
    """仓库现有库存（跨 category 求和，砍伐工具够不够看它）。"""
    if store is None:
        return {}
    out: dict[int, int] = {}
    for row in store.table_rows("farm_warehouse_item"):
        item_id = _int(row.get("item_id"))
        if item_id is None:
            continue
        out[item_id] = out.get(item_id, 0) + int(_int(row.get("count")) or 0)
    return out


def summary(doc: object, *, now_ms: int | None = None,
            stock: dict[int, int] | None = None) -> dict:
    """一份全景 → 两种地形的视图 + 计数（页面角标/CLI 共用）。"""
    trees_raw = next((m.get("fruit_trees") for m in _messages_of(doc)
                      if isinstance(m.get("fruit_trees"), list)), [])
    bushes_raw = next((m.get("flower_bushes") for m in _messages_of(doc)
                       if isinstance(m.get("flower_bushes"), list)), [])
    hives_raw = next((m.get("beehives") for m in _messages_of(doc)
                      if isinstance(m.get("beehives"), list)), [])
    trees = views(KIND_TREE, trees_raw, now_ms=now_ms, stock=stock)
    bushes = views(KIND_BUSH, bushes_raw, now_ms=now_ms, stock=stock)
    hives = views(KIND_HIVE, hives_raw, now_ms=now_ms, stock=stock)
    return {
        "trees": trees, "bushes": bushes, "hives": hives,
        "tree": len(trees), "tree_ripe": sum(1 for one in trees if one["ripe"]),
        "tree_withered": sum(1 for one in trees if one["withered"]),
        "bush": len(bushes),
        "bush_dead": sum(1 for one in bushes if one["withered"]),
        "bush_can_revive": sum(1 for one in bushes if one["can_revive"]),
        "hive": len(hives),
        "hive_ready": sum(1 for one in hives if one["can_harvest"]),
        "hive_honey": sum(one["honey"] for one in hives),
    }


# ============================================================================
# 七、自检
# ============================================================================


def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    catalog_mod.get_catalog()
    now = 1792487854303

    # ---- 状态判定：果树 ----
    growing = {"id": 11, "item_id": 106001, "x": 5, "y": 29, "collect_count": 1,
               "produce_start_time": now - 3_600_000, "left_time": 50_000_000,
               "product_status": 0, "revive_count": 0, "revive_status": 0}
    info = view(growing, KIND_TREE, now_ms=now)
    check("生长中：按 produce_start_time + 配置时长算还剩多久（不停格）",
          (not info["ripe"]) and info["can_harvest"] is False
          and "还剩" in info["state_text"], info["state_text"])
    check("苹果树的产出 = 苹果 205001、一轮收 3 次",
          info["product_id"] == 205001 and info["yield_total"] == 3,
          f"{info['product_id']} / {info['yield_total']}")

    ripe = dict(growing, produce_start_time=now - 20 * 3_600_000, left_time=-5)
    info = view(ripe, KIND_TREE, now_ms=now)
    check("left_time<=0 → 可收", info["ripe"] and info["can_harvest"], info["state_text"])
    check("可收时说明里写清到点时刻", "已到点" in info["state_text"], info["state_text"])

    # 2026-10-30 用户文档里六份抓包原样（item 106001 / 106008）：
    # 这张表就是尺子 —— 一条都不许再改回去。注意第三、四行的 rc 是 **0 → 1**：
    # 枯萎时 `revive_count` 还是 0，**复活成功那一下才变 1**。
    captured = [
        # (名字, revive_count, collect_count, 枯萎?, 可复活?)
        ("新种（rc=0 cc=0）", 0, 0, False, False),
        ("收过 1 次（rc=0 cc=1）", 0, 1, False, False),
        ("收过 2 次（rc=0 cc=2）", 0, 2, False, False),
        ("收完 3 次枯萎（rc=0 cc=3）", 0, 3, True, True),
        ("复活后重新长第 4 次（rc=1 cc=3）", 1, 3, False, False),
        ("收完 4 次只能砍（rc=1 cc=4）", 1, 4, True, False),
    ]
    captured_bad = []
    for label, rc, cc, want_withered, want_revive in captured:
        got = view(dict(growing, id=12, revive_count=rc, revive_status=0,
                        collect_count=cc), KIND_TREE, now_ms=now)
        if got["withered"] != want_withered or got["can_revive"] != want_revive:
            captured_bad.append(f"{label} → 枯萎{got['withered']}/可复活{got['can_revive']}")
    check("抓包六态判定逐条对得上（枯萎=collect_count 到达上限；rc 是「复活过几次」）",
          not captured_bad, "；".join(captured_bad))
    info = view(dict(growing, id=12, revive_count=0, revive_status=0, collect_count=3),
                KIND_TREE, now_ms=now)
    check("收完 3 次 → 枯萎、待复活、可收获为否",
          info["withered"] and info["can_revive"] and not info["can_harvest"]
          and "待复活" in info["state_text"] and info["summary"] == "已收 3/4 次",
          f"{info['state_text']} ｜ {info['summary']}")
    info = view(dict(growing, id=13, revive_count=1, revive_status=0, collect_count=3,
                     produce_start_time=now - 60_000), KIND_TREE, now_ms=now)
    check("复活成功（rc=1 cc=3）→ 不是枯萎，正在长第 4 次",
          (not info["withered"]) and (not info["can_revive"]) and "生长中" in info["state_text"],
          info["state_text"])
    info = view(dict(growing, revive_count=1, revive_status=0, collect_count=4),
                KIND_TREE, now_ms=now)
    check("收完 4 次 → 枯萎但只能砍（不给复活、不给请好友）",
          info["withered"] and not info["can_revive"] and not info["can_request"]
          and "只能砍" in info["state_text"], info["state_text"])
    info = view(dict(growing, id=12, revive_count=0, revive_status=2, collect_count=3),
                KIND_TREE, now_ms=now)
    check("revive_status=RECEIVE 只能送感谢信（既不给复活也不给请求）",
          info["withered"] and not info["can_revive"] and not info["can_request"],
          info["state_text"])
    info = view(dict(growing, id=12, revive_count=0, revive_status=1, collect_count=3),
                KIND_TREE, now_ms=now)
    check("已经请过好友 → 仍可自己复活，但不重复发请求",
          info["withered"] and info["can_request"] is False
          and "已请好友" in info["state_text"], info["state_text"])

    # 后面「计划 / 执行」那几段拿它当样本：收完 3 次、正等人复活的那棵（rc 还是 0）
    withered = dict(growing, id=12, x=7, revive_count=0, revive_status=0, collect_count=3)

    # ---- 状态判定：花丛 ----
    bush = {"id": 21, "item_id": 108001, "x": 39, "y": 24, "collect_count": 120,
            "revive_count": 0, "revive_status": 0, "last_collect_time": now - 600_000}
    info = view(bush, KIND_BUSH, now_ms=now)
    check("花丛有蜜：说清还剩多少（不是「收获」）",
          (not info["withered"]) and info["can_harvest"] is False
          and "有花蜜 120/250" in info["state_text"], info["state_text"])
    check("花丛不给「收获」按钮（花蜜在蜂箱收）", info["can_harvest"] is False, "")
    dead = dict(bush, collect_count=0)
    info = view(dead, KIND_BUSH, now_ms=now)
    check("花丛 collect_count=0 → 枯竭可复活",
          info["withered"] and info["can_revive"] and "可复活" in info["state_text"],
          info["state_text"])
    info = view(dict(dead, revive_count=1), KIND_BUSH, now_ms=now)
    check("复活过的花丛只能砍", info["withered"] and not info["can_revive"]
          and "只能砍" in info["state_text"], info["state_text"])

    # ---- 状态判定：蜂箱（2026-10-29 抓包原样） ----
    hive = {"id": 9236366803, "item_id": 107001, "x": 16, "y": 30, "rotate": 0,
            "level": 0, "collect_count": 100, "bee_count": 3,
            "time": 1745564773126, "build_status": 0}
    info = view(hive, KIND_HIVE, now_ms=now)
    check("蜂箱产物走两跳配置（107001 → 104010 蜜蜂 → 211001 蜂糖）",
          info["product_id"] == 211001, str(info["product_id"]))
    check("满箱 100 蜜 → 可收", info["can_harvest"] and info["auto_ready"]
          and "可收：箱内 100/100 蜜" in info["state_text"], info["state_text"])
    empty = dict(hive, collect_count=0)
    info = view(empty, KIND_HIVE, now_ms=now)
    check("空箱 → 不可收（要满 100 才能收）",
          (not info["can_harvest"]) and (not info["auto_ready"])
          and "还差 100" in info["state_text"], info["state_text"])
    check("蜂箱不给倒计时（抓包里没有 produce_start_time / left_time，不编时刻）",
          "还剩" not in info["state_text"] and "已到点" not in info["state_text"],
          info["state_text"])

    planned = plan(OP_HARVEST, KIND_HIVE, hive)
    check("收蜂糖：`beehive/harvest`，body 用 beehive_id + item_id=211001",
          planned.get("ok") and planned["path"] == PATH_BEEHIVE_HARVEST
          and planned["params"] == {"beehive_id": 9236366803, "item_id": 211001},
          f"{planned.get('path')} {planned.get('params')}")
    planned = plan(OP_HARVEST, KIND_HIVE, empty)
    check("没满箱本地就拦下（一条都不发）",
          (not planned.get("ok")) and "还没满箱" in str(planned.get("why")),
          str(planned.get("why")))
    check("蜂箱只有收蜜一个动作（复活/砍伐直接拒）",
          all(not plan(op, KIND_HIVE, hive).get("ok")
              for op in (OP_REVIVE, OP_REQUEST, OP_CLEAN)), "")
    check("点号 `hive:` 能认回来", parse_point("hive:9236366803") == (KIND_HIVE, 9236366803),
          str(parse_point("hive:9236366803")))

    # 判据 = 满箱（用户 2026-10-29 确认「要到 100 才能收」）：手动和自动同一把尺
    part = dict(hive, collect_count=5)
    check("只有 5 蜜：手动也不收（要满 100），并说清还差多少",
          (not view(part, KIND_HIVE, now_ms=now)["can_harvest"])
          and (not view(part, KIND_HIVE, now_ms=now)["auto_ready"])
          and "还差 95" in view(part, KIND_HIVE, now_ms=now)["state_text"],
          view(part, KIND_HIVE, now_ms=now)["state_text"])
    no_bee = dict(hive, collect_count=5, bee_count=0)
    check("箱里没蜜蜂、蜜也没满 → 依然不收（判据是满箱，不是「还有没有蜜蜂」）",
          not view(no_bee, KIND_HIVE, now_ms=now)["auto_ready"], "")

    # ---- 20046 实测（2026-10-29）：满箱也可能被拒，因为本地快照可能过期 ----
    probe = dict(hive, id=7654321)
    check("没被拒过时：满箱 → 自动口径可收",
          view(probe, KIND_HIVE, now_ms=now)["auto_ready"], "")
    note_hive_refusal(probe, at_ms=now)
    info = view(probe, KIND_HIVE, now_ms=now)
    check("被 20046 拒过：同数值 → 自动口径不再试（手动仍可点，人是判官）",
          (not info["auto_ready"]) and info["can_harvest"]
          and "服务端说还不能收" in info["state_text"], info["state_text"])
    info = view(probe, KIND_HIVE, now_ms=now + HIVE_REFUSE_BACKOFF_MS + 1)
    check("冷却到期 → 重新允许试一次", info["auto_ready"], info["state_text"])
    info = view(dict(probe, collect_count=120), KIND_HIVE, now_ms=now)
    check("蜜量涨了（100 → 120）→ 冷却当场作废，值得再试",
          info["auto_ready"], info["state_text"])
    _HIVE_REFUSED.pop(7654321, None)

    # ---- 工具优先级（客户端 tryCut 逐字）----
    tool = tool_for(106001, {901007: 1})
    check("砍树优先用绑定园艺刀 901007（不烧买来的工具）", tool["item_id"] == 901007, str(tool))
    tool = tool_for(106001, {901003: 2})
    check("没有园艺刀 → 用配置里的木锯 901003", tool["item_id"] == 901003, str(tool))
    tool = tool_for(106001, {901006: 1})
    check("木锯没有但有绑定木锯 → 用 901003+3=901006", tool["item_id"] == 901006, str(tool))
    tool = tool_for(106001, {})
    check("一件工具都没有 → ok=False（一件都不发）", tool["ok"] is False and tool["need"] == 1,
          str(tool))
    check("花丛 108001 的工具 = 铁铲 901001", material_of(108001)[0] == 901001, str(material_of(108001)))

    # ---- 计划 ----
    stock = {901007: 1, 205001: 99}
    plan_ok = plan(OP_HARVEST, KIND_TREE, ripe, now_ms=now, stock=stock, farm_id="985")
    check("收获的计划 = fruit/harvest + {tree_id, item_id:205001}",
          plan_ok["ok"] and plan_ok["path"] == PATH_TREE_HARVEST
          and plan_ok["params"] == {"tree_id": 11, "item_id": 205001}, str(plan_ok.get("params")))
    check("没熟就不发（本地拦下）",
          plan(OP_HARVEST, KIND_TREE, growing, now_ms=now, stock=stock)["ok"] is False, "")
    check("花丛没有收获动作（明确说清）",
          plan(OP_HARVEST, KIND_BUSH, bush, now_ms=now, stock=stock)["ok"] is False
          and "蜂箱" in plan(OP_HARVEST, KIND_BUSH, bush, now_ms=now)["why"], "")
    plan_ok = plan(OP_REVIVE, KIND_TREE, withered, now_ms=now, stock=stock, farm_id="985100000000002")
    check("复活的计划 = tree/revive + {revive_farm_id, id}",
          plan_ok["ok"] and plan_ok["path"] == PATH_TREE_REVIVE
          and plan_ok["params"] == {"revive_farm_id": "985100000000002", "id": 12},
          str(plan_ok.get("params")))
    check("读不到 farm_id 就不复活",
          plan(OP_REVIVE, KIND_TREE, withered, now_ms=now, stock=stock)["ok"] is False, "")
    plan_ok = plan(OP_CLEAN, KIND_TREE, growing, now_ms=now, stock=stock)
    check("砍伐的计划带 cost_item_id / clean_tree_new=1 / rainbow_coin=0",
          plan_ok["ok"] and plan_ok["params"].get("cost_item_id") == 901007
          and plan_ok["params"].get("clean_tree_new") == 1
          and plan_ok["params"].get("rainbow_coin") == 0, str(plan_ok.get("params")))
    check("缺工具 → 本地拦下并写明缺几件",
          plan(OP_CLEAN, KIND_TREE, growing, now_ms=now, stock={})["ok"] is False
          and "缺工具" in plan(OP_CLEAN, KIND_TREE, growing, now_ms=now, stock={})["why"], "")
    plan_ok = plan(OP_REQUEST, KIND_TREE, withered, now_ms=now, stock=stock)
    check("请求复活的计划 = tree/requestRevive + {id}",
          plan_ok["ok"] and plan_ok["path"] == PATH_TREE_REQUEST
          and plan_ok["params"] == {"id": 12}, str(plan_ok.get("params")))
    plan_ok = plan(OP_CLEAN, KIND_BUSH, dead, now_ms=now, stock={901001: 1})
    check("砍花丛走 flowerbush/clean",
          plan_ok["ok"] and plan_ok["path"] == PATH_BUSH_CLEAN
          and plan_ok["params"].get("cost_item_id") == 901001, str(plan_ok.get("params")))

    # ---- 点号解析 ----
    check("点号 `tree:11` 能解析", parse_point("tree:11") == (KIND_TREE, 11), "")
    check("点号 `bush:21` 能解析", parse_point("bush:21") == (KIND_BUSH, 21), "")
    check("乱写的点号返回 None（不猜）",
          parse_point("apple") is None and parse_point("tree:abc") is None, "")

    # ---- 预览请求（签名真算，但不发包）----
    preview = preview_request(OP_HARVEST, KIND_TREE, ripe, "selftest-token",
                              fv="3091", now_ms=now, stock=stock, ts=1792487854303)
    check("预览请求行是 POST /v1/game/farm/fruit/harvest",
          preview["request_text"].startswith("POST /v1/game/farm/fruit/harvest HTTP/1.1"),
          preview["request_text"].splitlines()[0])
    check("预览里 token 已打码", "selftest-token" not in preview["request_text"], "")
    check("签名是 32 位 hex", len(str(preview["body"]).split("sig=")[-1].split("&")[0]) == 32, "")

    # ---- 执行 + 回写（临时库，假传输层）----
    import tempfile

    import lover_db

    global TRANSPORT, REFRESH
    saved = TRANSPORT
    tmp = Path(tempfile.mkdtemp(prefix="farm_terrain_selftest_"))
    store = lover_db.Store(tmp / "t.sqlite3")
    doc = {"result": 1, "messages": [
        # 仿真实全景：msg_type=2 只有 `official_farm_id`（另一套编号，**不是**农场 ID），
        # 真农场 ID 在别的段（这里用船运 msg_type=38 仿 2026-10-30 的真实快照）。
        {"msg_type": 2, "official_farm_id": "985100000000002", "name": "自检农场"},
        {"msg_type": 38, "op_time": 1793351366801, "farm_id": "985100000000003"},
        {"fruit_trees": [dict(ripe), dict(withered)], "flower_bushes": [dict(dead)]}]}
    store.save_snapshot(doc, {"note": "selftest"}, source="selftest", kind="selftest")
    rows = rows_of(store, KIND_TREE)
    check("库里的地形行能按 kind 取出来", len(rows) == 2, str(len(rows)))
    check("farm_id 认段级 `farm_id`（不拿 official_farm_id 冒充 —— 复活曾因此传错）",
          farm_id_of(store) == "985100000000003", farm_id_of(store))

    calls: list[tuple[str, str]] = []

    def fake_ok(path, body, *, timeout, use_proxy):
        calls.append((path, body))
        return 200, json.dumps({"result": 1, "messages": [
            {"msg_type": 102, "warehouses": [{"category": 1,
                                              "items_inc": [{"item_id": 205001, "count": 1}]}]}]})

    TRANSPORT = fake_ok
    try:
        result = run(store, OP_HARVEST, KIND_TREE, ripe, "selftest-token", fv="3091", now_ms=now)
        check("受理 → status=ok，只发 1 条", result["status"] == "ok" and len(calls) == 1,
              f"{result['status']} {len(calls)}")
        check("受理后回写 collect_count+1",
              (next((r for r in rows_of(store, KIND_TREE)
                     if _int(r.get("id")) == 11), {}).get("collect_count")) == 2,
              str([r.get("collect_count") for r in rows_of(store, KIND_TREE)]))

        calls.clear()

        def fake_reject(path, body, *, timeout, use_proxy):
            calls.append((path, body))
            return 200, json.dumps({"result": 4, "error_msg": "植物没有枯萎"})

        TRANSPORT = fake_reject
        result = run(store, OP_REVIVE, KIND_TREE, withered, "selftest-token", fv="3091",
                     now_ms=now, farm_id="985", at_ms=now)
        check("服务端拒绝 → status=error 且带原文",
              result["status"] == "error" and "植物没有枯萎" in result["message"], result["message"])
        check("被拒时**不回写**（本地保持原样）",
              (next((r for r in rows_of(store, KIND_TREE)
                     if _int(r.get("id")) == 12), {}).get("revive_count")) == 0,
              "revive_count 本来就该是 0（枯萎时服务端也没动它），被拒也不许动")

        def fake_boom(path, body, *, timeout, use_proxy):
            raise OSError("boom")

        TRANSPORT = fake_boom
        result = run(store, OP_CLEAN, KIND_TREE, growing, "selftest-token", fv="3091",
                     now_ms=now, stock={901007: 1})
        check("网络异常 → status=error（不重试、不吞异常）",
              result["status"] == "error" and "网络错误" in result["message"], result["message"])
        check("网络异常也不回写", len(rows_of(store, KIND_TREE)) == 2, "")

        TRANSPORT = fake_ok
        result = run(store, OP_REQUEST, KIND_TREE, withered, "selftest-token", fv="3091",
                     now_ms=now)
        check("请求复活受理 → 本地标成 status=REQUEST",
              result["status"] == "ok"
              and (next((r for r in rows_of(store, KIND_TREE)
                         if _int(r.get("id")) == 12), {}).get("revive_status")) == 1,
              result["message"])

        # 复活受理后的回写口径（文档抓包：复活只把 revive_count 0→1，**不动** collect_count）
        revived = run(store, OP_REVIVE, KIND_TREE, dict(withered, revive_status=1),
                      "selftest-token", fv="3091", now_ms=now, farm_id="985", at_ms=now)
        revived_row = next((r for r in rows_of(store, KIND_TREE)
                            if _int(r.get("id")) == 12), {})
        check("复活受理 → revive_count 0→1、collect_count 仍是 3（接着长第 4 次）",
              revived["status"] == "ok" and revived_row.get("revive_count") == 1
              and revived_row.get("collect_count") == 3,
              f"{revived['status']} / rc={revived_row.get('revive_count')} "
              f"cc={revived_row.get('collect_count')}")

        # 收第 3 次 → 本地**不动** revive_count（枯萎由 collect_count 自己判出来）
        mirror(store, OP_HARVEST, KIND_TREE, dict(growing, id=11, collect_count=2), at_ms=now)
        row11 = next((r for r in rows_of(store, KIND_TREE) if _int(r.get("id")) == 11), {})
        check("收满 3 次 → collect_count=3、revive_count 仍 0（就是枯萎那一格）",
              row11.get("revive_count") == 0 and row11.get("collect_count") == 3
              and tree_withered(row11) and tree_can_revive(row11),
              f"rc={row11.get('revive_count')} cc={row11.get('collect_count')}")

        result = run(store, OP_CLEAN, KIND_TREE, dict(withered, id=12), "selftest-token",
                     fv="3091", now_ms=now, stock={901007: 1})
        check("砍伐受理 → 库里那一行被删掉",
              result["status"] == "ok" and len(rows_of(store, KIND_TREE)) == 1,
              f"{result['status']} / {len(rows_of(store, KIND_TREE))}")

        result = run(store, OP_REVIVE, KIND_BUSH, dead, "selftest-token", fv="3091",
                     now_ms=now, farm_id="985")
        bush_row = next(iter(rows_of(store, KIND_BUSH)), {})
        check("花丛复活受理 → collect_count 回满 250",
              result["status"] == "ok" and bush_row.get("collect_count") == BUSH_FULL,
              str(bush_row.get("collect_count")))

        # ---- 蜂箱：服务端说「还不能收」→ **先刷最新数据再判**（2026-10-29 用户要求）----
        hive_row = {"id": 9236366803, "item_id": 107001, "x": 16, "y": 30,
                    "collect_count": 100, "bee_count": 3, "build_status": 0}
        saved_refresh = REFRESH

        def fake_20046(path, body, *, timeout, use_proxy):
            calls.append((path, body))
            return 200, json.dumps({"result": 20046, "error_msg": "蜂蜜还不能收获"})

        # ① 刷新后箱里**没蜜了**（本地快照旧了）→ 不再发第二条，文案说清
        calls.clear()
        REFRESH = lambda _store, _kind: [dict(hive_row, collect_count=0)]
        TRANSPORT = fake_20046
        result = run(store, OP_HARVEST, KIND_HIVE, hive_row, "selftest-token",
                     fv="3091", now_ms=now)
        check("被 20046 拒 → 立刻刷一次最新全景（1 条只读），用新数据重判",
              result["status"] == "error" and len(calls) == 1
              and result.get("honey_now") == 0 and "已取最新全景" in str(result.get("refreshed")),
              f"{result['status']} / calls={len(calls)} / honey_now={result.get('honey_now')}")
        check("刷新后箱里没蜜 → 明确写「箱里现在没蜜了」，不重发",
              "箱里现在没蜜了" in result["message"], result["message"][:120])

        # ② 刷新后蜜量变了（100 → 120）→ 用新数据再发一次（最多一次）
        calls.clear()
        REFRESH = lambda _store, _kind: [dict(hive_row, collect_count=120)]
        seq = {"n": 0}

        def fake_20046_then_ok(path, body, *, timeout, use_proxy):
            calls.append((path, body))
            seq["n"] += 1
            if seq["n"] == 1:
                return 200, json.dumps({"result": 20046, "error_msg": "蜂蜜还不能收获"})
            return 200, json.dumps({"result": 1, "messages": []})

        TRANSPORT = fake_20046_then_ok
        result = run(store, OP_HARVEST, KIND_HIVE, hive_row, "selftest-token",
                     fv="3091", now_ms=now)
        check("蜜量变了 → 刷新后自动重发一次，受理即停（共 2 条写请求）",
              result["status"] == "ok" and len(calls) == 2
              and result.get("retried_after_refresh") is True,
              f"{result['status']} / calls={len(calls)}")
        REFRESH = saved_refresh

        # ---- 多行：一条一条发、第一次失败就停 ----
        calls.clear()
        many = run_many(store, OP_HARVEST, KIND_TREE, [growing, ripe],
                        "selftest-token", fv="3091", limit=5, delay=0, now_ms=now)
        check("多行执行：第一行不满足就停（只发了 0 条写请求）",
              many["rows"] and many["rows"][0]["status"] == "skipped" and not calls,
              str([one["status"] for one in many["rows"]]))
    finally:
        TRANSPORT = saved
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        print(f"{'✓' if ok else '✗'} {name}" + (f"  ← {detail}" if detail and not ok else ""))
    print(f"\n自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


# ============================================================================
# 八、CLI
# ============================================================================


def head_of(info: dict) -> str:
    """`蜂箱 #123` / `果树 苹果树 #123` —— 名字与种类同名时只说一次。"""
    name = info.get("name") or ""
    if name == info.get("kind_label"):
        return f"{name} #{info.get('id')}"
    return f"{info.get('kind_label')} {name} #{info.get('id')}"


def describe(info: dict) -> str:
    """一行地形 → 一句人话（页面 hint / 预演 / CLI 共用）。"""
    bits = [head_of(info), f"({_s(info['x'])},{_s(info['y'])})",
            info["state_text"], info["summary"]]
    tool = info.get("tool") or {}
    if info.get("kind") == KIND_TREE and tool:
        bits.append("工具 " + (item_label(tool["item_id"]) if tool.get("ok")
                               else f"缺 {tool['need']} 件 {item_label(tool['item_id'])}"))
    return " ｜ ".join(bits)


def main() -> int:
    if sys.stdout is not None:                     # pythonw 下 stdout 是 None
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="农场果树 / 花丛：状态 + 收获 / 复活 / 请求复活 / 砍伐")
    parser.add_argument("--state", action="store_true",
                        help="打印库里的果树 / 花丛 / 蜂箱状态（不发包）")
    parser.add_argument("--refresh", action="store_true", help="先取一次最新全景再打印（1 条只读）")
    parser.add_argument("--harvest", metavar="ID", help="收这一棵树（ID = 树实例 id）")
    parser.add_argument("--hive", metavar="ID", help="收这一只蜂箱的蜂糖（ID = 蜂箱实例 id）")
    parser.add_argument("--revive", metavar="ID", help="复活这一棵/丛")
    parser.add_argument("--request", metavar="ID", help="请好友复活这一棵/丛")
    parser.add_argument("--clean", metavar="ID", help="砍掉这一棵/丛（不可逆）")
    parser.add_argument("--kind", choices=[KIND_TREE, KIND_BUSH, KIND_HIVE], default=None,
                        help="配合 --revive/--request/--clean 指定是树还是花丛（默认树）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--proxy", action="store_true", help="走系统代理（默认直连）")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    import lover_db
    import paths

    store = lover_db.Store(paths.DB_PATH)
    try:
        if args.refresh:
            rows_of(store, KIND_TREE, refresh=True, timeout=args.timeout,
                    use_proxy=args.proxy)
        snap = store.current_snapshot() or {}
        stock = stock_of(store)
        now = _now_ms()
        trees = views(KIND_TREE, rows_of(store, KIND_TREE), now_ms=now, stock=stock)
        bushes = views(KIND_BUSH, rows_of(store, KIND_BUSH), now_ms=now, stock=stock)
        hives = views(KIND_HIVE, rows_of(store, KIND_HIVE), now_ms=now, stock=stock)
        acts = (args.harvest, args.hive, args.revive, args.request, args.clean)
        if args.state or not any(acts):
            print(f"快照 #{snap.get('id')}（{snap.get('taken_at')}）｜"
                  f"farm_id {farm_id_of(store) or '—'}")
            print(f"果树 {len(trees)} 棵（可收 {sum(1 for one in trees if one['ripe'])} / "
                  f"枯萎 {sum(1 for one in trees if one['withered'])}）")
            for one in trees:
                print("  " + describe(one))
            print(f"花丛 {len(bushes)} 丛（枯竭 {sum(1 for one in bushes if one['withered'])}）")
            for one in bushes:
                print("  " + describe(one))
            print(f"蜂箱 {len(hives)} 只（可收 {sum(1 for one in hives if one['can_harvest'])} / "
                  f"箱内共 {sum(one['honey'] for one in hives)} 蜜）")
            for one in hives:
                print("  " + describe(one))
            if not trees and not bushes and not hives:
                print("  本号快照里没有这三种地块（果树 106xxx 要 Lv15、花丛 108xxx 要 Lv39）")
            if not any(acts):
                return 0

        op, raw_id, kind = None, None, None
        for flag, name, forced in ((args.harvest, OP_HARVEST, KIND_TREE),
                                   (args.hive, OP_HARVEST, KIND_HIVE),
                                   (args.revive, OP_REVIVE, None),
                                   (args.request, OP_REQUEST, None),
                                   (args.clean, OP_CLEAN, None)):
            if flag:
                op, raw_id = name, _int(flag)
                kind = forced or args.kind or KIND_TREE
                break
        if op is None or raw_id is None:
            print("✗ 没有可执行的动作（--harvest/--hive/--revive/--request/--clean 都要给实例 id）")
            return 2
        row = next((one for one in rows_of(store, kind) if _int(one.get("id")) == raw_id), None)
        if row is None:
            print(f"✗ 库里没有 {KIND_LABELS.get(kind)} #{raw_id}（先 --refresh 取一次最新）")
            return 2
        result = run(store, op, kind, row, timeout=args.timeout, use_proxy=args.proxy,
                     stock=stock, farm_id=farm_id_of(store))
        print(f"{result['status']}：{result.get('label') or raw_id} → {result.get('message')}")
        if result.get("writeback"):
            print(f"  回写：{result['writeback']}")
        return 0 if result["status"] == "ok" else 1
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
