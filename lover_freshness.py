#!/usr/bin/env python3
"""写请求前的「数据新鲜度」闸 —— 拿过期数据做判断，比不发包更糟。

为什么单独一层
--------------
2026-10-29 蜂箱那次：本地快照说箱里 100 蜜，真实只有 50，按 100 去收 →
服务端回 `20046 蜂蜜还不能收获`。**判据没错（满 100 才能收），错的是判断所依据的数据
已经过期**。这类错误不报错、只「白跑 + 误判」，所以要在**所有自动发包**前统一加一道闸，
而不是每个动作各写一遍。

口径
----
* 「域」= 动作 id 的前两段（`farm.hive.harvest` → `farm.hive`），每个域一个上限
  `FRESH_LIMITS_MS`，可单独调；
* **自动通道（`auto=True`）硬拦**：超龄直接不让发 —— 宁晚一轮，不拿旧数瞎发；
* **手动（`auto=False`）只提醒**：人是判官，只给一句「数据是 N 分钟前的」，不挡；
* **拿不到 `base_ms`（不知道多旧）不拦** —— 没有时间戳不等于数据坏。

阈值怎么定
----------
看「判据依赖的东西会不会自己变」：
* 蜂箱 10 分钟：蜜量只会涨/被收，本地算不出，全靠服务端那个数；
* 果树/农田/工厂 15 分钟：成熟时刻是**本地按时间锚点算**的，稳；但枯萎/复活状态会变；
* 订单/火车/市场 30 分钟：本来就有各自的 recheck，闸只兜底。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

MINUTE = 60_000

#: 域 → 「数据最多能有多旧」（毫秒）。加一行就能给新动作定阈值。
FRESH_LIMITS_MS: dict[str, int] = {
    "farm.hive": 10 * MINUTE,       # 箱内蜜量：本地算不出，只能看服务端
    # 鱼饵垂钓（2026-10-29）：`left_time` / `fish_count` 是周期判据，只能在服务端；
    # 而且一次垂钓就改 fish_count —— 拿 10 分钟前的周期判断，会对着周期已满再发一条。
    "farm.fishery": 10 * MINUTE,
    "farm.orchard": 15 * MINUTE,    # 果树/花丛：成熟时刻本地算得出，枯萎状态会变
    "harvest": 10 * MINUTE,         # 农田收获
    "factory": 15 * MINUTE,         # 工厂完工时刻本地算得出
    "animal": 15 * MINUTE,          # 养殖（喂/收）
    "order": 15 * MINUTE,           # 订单会过期
    "warehouse": 30 * MINUTE,       # 补货/出售
    "checkin": 60 * MINUTE,         # 打卡走小程序链路，与农场数据无关，阈值只兜底
    "farm.market": 30 * MINUTE,
    "farm.npc": 30 * MINUTE,
    "farm.train": 30 * MINUTE,
    "farm.nest": 30 * MINUTE,
    "farm.panda": 30 * MINUTE,
}

#: 没登记的域用这个
DEFAULT_LIMIT_MS = 30 * MINUTE


def domain_of(action_id: object) -> str:
    """动作 id → 域（**注册表里的键**，不是死的切法）。

    `farm.hive.harvest` → `farm.hive`；`harvest.item` → `harvest`；`farm.panda` →
    `farm.panda`；`order.auto` → `order`。先试前两段，再试第一段，都不在表里就退回
    前两段（新动作没登记也不会抛错，只是走默认阈值）。
    """
    parts = [part for part in str(action_id or "").split(".") if part]
    if not parts:
        return ""
    candidates = []
    if len(parts) >= 2:
        candidates.append(".".join(parts[:2]))
    candidates.append(parts[0])
    for candidate in candidates:
        if candidate in FRESH_LIMITS_MS:
            return candidate
    return candidates[0]


def limit_of(action_id: object, limits: dict | None = None) -> int:
    table = FRESH_LIMITS_MS if limits is None else limits
    return int(table.get(domain_of(action_id), DEFAULT_LIMIT_MS))


def human(ms: object) -> str:
    """毫秒 → 「3 分钟」/「2 小时」（负数/None 给「—」）。"""
    try:
        value = int(ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if value < 0:
        return "—"
    if value < MINUTE:
        return f"{value // 1000} 秒"
    if value < 60 * MINUTE:
        return f"{value // MINUTE} 分钟"
    return f"{value // (60 * MINUTE)} 小时"


@dataclass(frozen=True)
class Verdict:
    """闸门结论：`blocked` 才是「一条都不许发」。"""

    blocked: bool
    domain: str
    age_ms: int              # -1 = 不知道（没有 base_ms）
    limit_ms: int
    message: str = ""

    def describe(self) -> str:
        if not self.message:
            return f"数据够新（{human(self.age_ms)}，上限 {human(self.limit_ms)}）"
        return self.message


def check(action_id: object, base_ms: object, *, now_ms: int | None = None,
          auto: bool = True, limits: dict | None = None) -> Verdict:
    """这次发包前，数据够新吗？

    `base_ms` 是这份快照的时刻（`Context.base_ms`）。拿不到就不拦 —— 不知道多旧，
    不等于数据坏；真正的兜底是「被拒就刷新」（见 `farm_terrain._hive_refresh`）。
    """
    limit = limit_of(action_id, limits)
    domain = domain_of(action_id)
    try:
        base = int(base_ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        base = 0
    if base <= 0:
        return Verdict(False, domain, -1, limit)
    now = int(now_ms) if now_ms is not None else int(__import__("time").time() * 1000)
    age = now - base
    if age <= limit:
        return Verdict(False, domain, age, limit)
    head = f"数据是 {human(age)}前的（上限 {human(limit)}）"
    if auto:
        return Verdict(True, domain, age, limit,
                       f"{head} —— 不拿过期数据下判断，先刷新最新数据再发")
    return Verdict(False, domain, age, limit, f"（提醒）{head} —— 结论可能已经变了")


# ============================================================================
# 自检
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check_one(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    now = 1_792_000_000_000

    check_one("域 = 动作 id 前两段",
              domain_of("farm.hive.harvest") == "farm.hive"
              and domain_of("harvest.item") == "harvest"
              and domain_of("checkin.daily") == "checkin"
              and domain_of("") == "", str([domain_of(x) for x in
                                            ("farm.hive.harvest", "harvest.item",
                                             "checkin.daily", "")]))
    check_one("蜂箱阈值 10 分钟、订单 15 分钟、未登记 30 分钟",
              limit_of("farm.hive.harvest") == 10 * MINUTE
              and limit_of("order.auto") == 15 * MINUTE
              and limit_of("nope.nope.x") == DEFAULT_LIMIT_MS,
              str([limit_of("farm.hive.harvest"), limit_of("order.auto"), limit_of("nope")]))

    fresh = check("farm.hive.harvest", now - 60_000, now_ms=now, auto=True)
    check_one("9 分钟前的数据：自动照发", (not fresh.blocked) and fresh.age_ms == 60_000,
              fresh.describe())

    stale = check("farm.hive.harvest", now - 11 * MINUTE, now_ms=now, auto=True)
    check_one("11 分钟前的数据：**自动硬拦**，并说清超了多少",
              stale.blocked and "11 分钟" in stale.message and "10 分钟" in stale.message,
              stale.describe())

    manual = check("farm.hive.harvest", now - 11 * MINUTE, now_ms=now, auto=False)
    check_one("同一份数据手动不拦，只提醒（人是判官）",
              (not manual.blocked) and "提醒" in manual.message, manual.describe())

    unknown = check("farm.hive.harvest", 0, now_ms=now, auto=True)
    check_one("没有 base_ms（不知道多旧）→ 不拦",
              (not unknown.blocked) and unknown.age_ms == -1, unknown.describe())

    custom = check("farm.hive.harvest", now - 5 * MINUTE, now_ms=now, auto=True,
                   limits={"farm.hive": 2 * MINUTE})
    check_one("阈值可传（测试/临时收紧不必改常量）", custom.blocked, custom.describe())

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"lover_freshness 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(selftest())
