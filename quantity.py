#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""需求量 / 现有量 / 正在生产量 —— 自动化判断数量的**唯一口径**（2026-10-17）

自动化里所有「还差多少 / 该排几锅 / 够不够喂」都必须走这里，三个数绝不能混用：

| 量 | 含义 | 数据来源 | 能直接用吗 |
|---|---|---|---|
| **需求量** `need` | 这次一共要满足多少 | 调用方给：喂 N 只 × 每只份数；订单要的件数；补货 = 上限 − 现有 | — |
| **现有量** `have` | 仓库里此刻真正能用的 | `farm_warehouse_item.count` | ✅ 能喂 / 能交单 / 能当原料 |
| **正在生产量** `producing` | 已排进工厂、还没完工 | `farm_factory_product` 里 `left_time>0` 的锅 × 每锅产量 | ❌ 不能直接用，只能「等」 |
| **完工待收** `incoming` | 已完工但还没入库 | 同上，`left_time<=0` 的锅 × 每锅产量 | ⚠️ 收了才是现有；同一轮先收再喂，可算「本轮可用」 |

派生量只有两种合法组合：

    usable    = have + incoming            # 现在（本轮内）做得了多少 —— 喂/交单只看这个
    available = usable + producing         # 全到齐后有多少
    short     = max(0, need - available)   # 还该生产多少 —— **必须扣在产**，否则每轮重复排
    unmet_now = max(0, need - usable)      # 现在做不了多少（该等，不该重复生产）

⚠ 三个反例，都是真的踩过的坑：

1. **自动喂养只按「仓库现有」算缺口** → 饲料厂刚排出 3 锅（9 份），下一轮 90 秒后又排 3 锅，
   槽位占满、谷仓原料被吃干（2026-10-17）。
2. **仓库补货只看「现有 < 下限」** → 工厂里明明已排 20 件，下一轮又排 20 件。
3. **订单自动删除只看「库存为 0」** → 20 件正在生产，单子还是被删了。

所以：**能不能马上做 → `usable`；还要不要生产 → `short`。** 两者不是同一个数。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import catalog
import factory_lover as fl

#: 谷仓（作物 / 原料）
CATEGORY_CROPS = 1
#: 货仓（工厂产物 / 动物产物）
CATEGORY_GOODS = 2

num = fl.num


# ============================================================================
# 一、基础事实：一锅几份、仓库多少、工厂里有什么
# ============================================================================

def yield_per(item_id: object) -> int:
    """**一锅 / 一块**产几份（配置表 `quantity`，缺省 1）。

    饲料 = 3（`203001`/`203002`），苹果等作物 = 3。这是「需求 → 锅数」换算的唯一依据：
    `ceil(缺口 / 每锅份数)`，绝不是「缺 7 份排 7 锅」。
    """
    iid = num(item_id)
    if iid is None:
        return 1
    entry = catalog.get_catalog().entry(iid) or {}
    raw = entry.get("raw_config") or {}
    per = num(raw.get("quantity"))
    return per if per and per > 0 else 1


def warehouse(store, item_id: object, *, category: int | None = None) -> int:
    """仓库现有量（`category=None` = 跨分类求和，与客户端判定同口径）。"""
    iid = num(item_id)
    if store is None or iid is None:
        return 0
    where: dict = {"item_id": iid}
    if category is not None:
        where["category"] = int(category)
    total = 0
    for row in store.table_rows("farm_warehouse_item", where=where):
        total += int(num(row.get("count")) or 0)
    return total


@dataclass
class Scan:
    """工厂队列里某件产物的分布（完工待收 / 在产，各自锅数 + 份数）。"""

    ready_pots: int = 0
    ready_units: int = 0
    growing_pots: int = 0
    growing_units: int = 0
    per_pot: int = 1


def scan_factories(factories, item_id: object) -> Scan:
    """扫全部工厂：这件产物有几锅完工待收、几锅在产。"""
    iid = num(item_id)
    per = yield_per(iid)
    out = Scan(per_pot=per)
    if iid is None:
        return out
    for factory in factories or []:
        for pot in getattr(factory, "ready", None) or []:
            if num(pot.get("item_id")) == iid:
                out.ready_pots += 1
        for pot in getattr(factory, "growing", None) or []:
            if num(pot.get("item_id")) == iid:
                out.growing_pots += 1
    out.ready_units = out.ready_pots * per
    out.growing_units = out.growing_pots * per
    return out


# ============================================================================
# 二、三量本体
# ============================================================================

@dataclass
class Quantity:
    """一件物品的三量 + 派生量（只算不发包）。"""

    item_id: int = 0
    need: int = 0                 # 需求量：这次要满足的总量
    have: int = 0                 # 现有量：仓库里真能用的
    incoming: int = 0             # 完工待收：本轮收了就能用
    producing: int = 0            # 正在生产量：还没完工，不能直接用
    per_pot: int = 1              # 一锅几份
    ready_pots: int = 0           # 完工待收的锅数
    pots: int = 0                 # 在产的锅数

    # ---- 派生量（只允许这两种组合） ----
    @property
    def usable(self) -> int:
        """现有 + 本轮能收进仓库的 = 现在真正能用的。"""
        return max(0, int(self.have)) + max(0, int(self.incoming))

    @property
    def available(self) -> int:
        """全部到齐（含在产）后会有多少 —— 只用来算「还该生产多少」。"""
        return self.usable + max(0, int(self.producing))

    @property
    def short(self) -> int:
        """还该生产多少（已扣现有 / 待收 / 在产）。"""
        return max(0, int(self.need) - self.available)

    @property
    def unmet_now(self) -> int:
        """现在做不了多少（该等，不该重复生产）。"""
        return max(0, int(self.need) - self.usable)

    @property
    def short_pots(self) -> int:
        """`short` 折成锅数（饲料一锅 3 份；作物一块 3 份）。"""
        return int(math.ceil(self.short / float(max(1, int(self.per_pot)))))

    @property
    def enough(self) -> bool:
        return self.short <= 0

    @property
    def waiting(self) -> bool:
        """够，但要靠在产到货（不能现在就喂/交单）。"""
        return self.enough and self.unmet_now > 0

    # ---- 人话 ----
    def describe(self, *, label: str = "", need: bool = True) -> str:
        bits: list[str] = []
        if need and self.need:
            bits.append(f"需 {self.need}")
        bits.append(f"现有 {self.have}")
        if self.incoming:
            bits.append(f"待收 {self.incoming}（{self.ready_pots} 锅）")
        if self.producing:
            bits.append(f"在产 {self.producing}（{self.pots} 锅）")
        if need and self.need:
            if self.short > 0:
                extra = f" → 排 {self.short_pots} 锅" if self.per_pot > 1 else ""
                bits.append(f"还差 {self.short}{extra}")
            elif self.waiting:
                bits.append(f"够了（等 {self.producing} 份在产到货）")
            else:
                bits.append("够了")
        head = f"{label} " if label else ""
        return head + " ｜ ".join(bits)


def measure(item_id: object, need: int = 0, *, store=None, factories=None,
            category: int | None = None, incoming: int | None = None,
            producing: int | None = None, per_pot: int | None = None,
            pots: int | None = None) -> Quantity:
    """量出一件物品的三量。

    `incoming` / `producing` 显式给值时以调用方为准（例如只算「本轮真会收的那座厂」）；
    不给就扫 `factories` 全部工厂。**注意**：`producing` 不会自动算进 `usable`。
    """
    iid = num(item_id) or 0
    per = int(per_pot) if per_pot else yield_per(iid)
    per = max(1, per)
    scan = scan_factories(factories, iid) if factories is not None else Scan(per_pot=per)
    if incoming is None:
        inc, ready_pots = scan.ready_units, scan.ready_pots
    else:
        inc = max(0, int(incoming))
        ready_pots = int(math.ceil(inc / float(per))) if inc else 0
    if producing is None:
        prod, growing_pots = scan.growing_units, scan.growing_pots
    else:
        prod = max(0, int(producing))
        growing_pots = int(math.ceil(prod / float(per))) if prod else 0
    if pots is not None:
        growing_pots = max(0, int(pots))
    return Quantity(item_id=iid, need=max(0, int(need)),
                    have=warehouse(store, iid, category=category),
                    incoming=inc, producing=prod, per_pot=per,
                    ready_pots=ready_pots, pots=growing_pots)


def measure_many(item_ids, *, store=None, factories=None, needs: dict | None = None,
                 category: int | None = None) -> dict[int, Quantity]:
    """批量量（`needs={item_id: 需求量}`）—— 自动喂养一轮就把这几件一次算清。"""
    needs = needs or {}
    out: dict[int, Quantity] = {}
    for item_id in item_ids or []:
        iid = num(item_id)
        if iid is None:
            continue
        out[iid] = measure(iid, int(needs.get(iid, 0) or 0), store=store,
                           factories=factories, category=category)
    return out


# ============================================================================
# 三、自检
# ============================================================================

class _StubStore:
    def __init__(self, rows):
        self.rows = rows

    def table_rows(self, name, where=None):
        if name != "farm_warehouse_item":
            return []
        out = []
        for row in self.rows:
            if where and any(row.get(k) != v for k, v in where.items()):
                continue
            out.append(row)
        return out


class _StubFactory:
    """假工厂：只提供 ready / growing 两个属性（与 fl.Factory 同形）。"""

    def __init__(self, ready=(), growing=()):
        self.ready = list(ready)
        self.growing = list(growing)


def _selftest() -> int:
    checks: list[tuple[bool, str]] = []

    def check(label, ok, detail=""):
        checks.append((bool(ok), f"{label}{('  ← ' + str(detail)) if detail and not ok else ''}"))

    FEED = 203001                     # 鸡饲料：一锅 3 份
    per = yield_per(FEED)
    check("饲料一锅 3 份（配置表 quantity）", per == 3, per)

    store = _StubStore([
        {"item_id": FEED, "category": 2, "count": 3},
        {"item_id": FEED, "category": 2, "count": 1},        # 两行同 id 要相加
    ])
    check("现有量跨行相加（3+1）", warehouse(store, FEED) == 4, warehouse(store, FEED))
    check("现有量按分类过滤", warehouse(store, FEED, category=2) == 4)
    check("仓库里没有的算 0", warehouse(store, 203002) == 0)
    check("没有库不炸，算 0", warehouse(None, FEED) == 0)

    fac = _StubFactory(ready=[{"item_id": FEED, "left_time": -1}],
                       growing=[{"item_id": FEED, "left_time": 120000},
                                {"item_id": FEED, "left_time": 200000},
                                {"item_id": 203002, "left_time": 90000}])   # 别的产品不算
    scan = scan_factories([fac], FEED)
    check("扫描：完工 1 锅 / 在产 2 锅（别的产品不算）",
          (scan.ready_pots, scan.growing_pots) == (1, 2), (scan.ready_pots, scan.growing_pots))
    check("扫描：份数 = 锅数 × 每锅 3",
          (scan.ready_units, scan.growing_units) == (3, 6),
          (scan.ready_units, scan.growing_units))

    # ---- 核心：需求 9 / 现有 0 / 待收 3 / 在产 6 → 一份都不用再排 ----
    q = measure(FEED, 9, store=_StubStore([]), factories=[fac])
    check("需求 9：待收 3 + 在产 6 → short=0（不再重复排产）", q.short == 0, q.describe())
    check("需求 9：现在能用的只有待收 3 → unmet_now=6", q.unmet_now == 6, q.describe())
    check("需求 9：够但要等 → waiting", q.waiting)
    check("需求 9：派生量 usable=3 / available=9", (q.usable, q.available) == (3, 9),
          (q.usable, q.available))

    # ---- 在产不算「现在能用」 ----
    q2 = measure(FEED, 9, store=_StubStore([]), factories=[_StubFactory(
        growing=[{"item_id": FEED, "left_time": 60000}] * 3)])
    check("在产 9 份不算现有：usable=0", q2.usable == 0, q2.describe())
    check("在产 9 份能抵需求：short=0", q2.short == 0, q2.describe())
    check("在产 9 份但没到货：unmet_now=9", q2.unmet_now == 9, q2.describe())

    # ---- 现有 3 / 在产 3 / 需求 9 → 还差 3 → 排 1 锅 ----
    q3 = measure(FEED, 9, store=_StubStore([{"item_id": FEED, "category": 2, "count": 3}]),
                 factories=[_StubFactory(growing=[{"item_id": FEED, "left_time": 5000}])])
    check("需求 9 / 现有 3 / 在产 3 → 还差 3", q3.short == 3, q3.describe())
    check("还差 3 份 → 排 1 锅（不是 3 锅）", q3.short_pots == 1, q3.short_pots)

    # ---- 现有 4 / 无在产 / 需求 9 → 差 5 → 2 锅 ----
    q4 = measure(FEED, 9, store=store)
    check("需求 9 / 现有 4 → 差 5", q4.short == 5, q4.describe())
    check("差 5 份 → 2 锅（向上取整）", q4.short_pots == 2, q4.short_pots)

    # ---- 需求 0 → 什么都不用排 ----
    q5 = measure(FEED, 0, store=_StubStore([]))
    check("需求 0 → short=0 / 不排锅", q5.short == 0 and q5.short_pots == 0, q5.describe())

    # ---- 现有已超需求 → 不排 ----
    q6 = measure(FEED, 2, store=store)
    check("现有 4 ≥ 需 2 → short=0 且不 waiting", q6.short == 0 and not q6.waiting, q6.describe())

    # ---- 显式 incoming / producing 优先（调用方只算「本轮真会收的」） ----
    q7 = measure(FEED, 9, store=_StubStore([]), factories=[fac], incoming=3, producing=0)
    check("显式 incoming=3 / producing=0 → 还差 6", q7.short == 6, q7.describe())
    check("显式值折锅数", (q7.ready_pots, q7.pots) == (1, 0), (q7.ready_pots, q7.pots))

    # ---- 文案要能一眼看出三量 ----
    text = q.describe(label="鸡饲料")
    check("文案含需/现有/待收/在产", all(k in text for k in ("需 9", "现有 0", "待收 3", "在产 6")), text)
    check("文案对「够但要等」有提示", "到货" in q.describe(), q.describe())

    # ---- 批量 ----
    many = measure_many([FEED, 203002], store=store,
                        needs={FEED: 9}, factories=[fac])
    check("批量量：两件都算出来", set(many) == {FEED, 203002}, set(many))
    check("批量量：需求只给 FEED", many[FEED].need == 9 and many[203002].need == 0)

    # ---- 作物也走同一口径（一块 3 份） ----
    check("作物一块也是 quantity 份（苹果 205001 每块 3）", yield_per(205001) == 3, yield_per(205001))

    passed = sum(1 for ok, _ in checks if ok)
    for ok, label in checks:
        if not ok:
            print(f"✗ {label}")
    print(f"quantity.py 自检 {passed}/{len(checks)}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print(__doc__)
