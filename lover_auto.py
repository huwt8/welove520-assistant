#!/usr/bin/env python3
"""恋人空间 —— **农田自动收获**：种植成功后按剩余时间排程，成熟那一刻自动收。

它做什么（一句话）
==================
把「本地计时」（`lover_tick`）和「操作层的收获」（`lover_actions` 的 `harvest.ripe`）接起来：

    种植成功 → 库里有了 plant_item_id + left_time
             → 到期时刻 = snapshot.taken_ms + left_time      ← 本地算，不发包
    到点     → 用「含已到期」口径挑出成熟地块（同界面那个按钮）
             → 预演 → 逐条新 ts/新签名 → 服务端 result==1 才回写 → 记流水

「是否种植成功」由**回写**天然保证：`apply_plant_response()` 只有在服务端 `result==1` 时才写
`plant_item_id / plant_time / left_time`；没成功的地块根本不会出现在排程里。所以这里不需要另记
一张「种植计划表」——**库里的地块状态就是排程本身**，快照一变（收获后变空地）排程自动消失。

频率纪律（和 `lover_pace` 一视同仁，写操作也要有节制）
--------------------------------------------------------
* **两轮之间**至少隔 `min_interval_ms`（默认 20 秒）—— 同一批地块不会被连收，防抖；
* **不设轮次上限**（2026-10-20 用户要求：农田收获不要设上限轮次）：
  成熟的**有多少收多少** —— 没有「每轮最多几块」、也没有「每天最多几轮」。
  想限量时显式给 `max_fields_per_round` / `max_rounds_per_day` 一个正数即可；
* **失败退避**：失败即停 + 冷却 `120s × 2^(n-1)`（上限 10 分钟），落库跨进程生效；
* **快照太旧先刷新**（默认 > 5 分钟）：拿过期快照去写可能「收了个空气」，本轮先不写，
  交给 `lover_pace` 节流后的采集，下一轮再收；
* 全程不重试、逐条新 ts、失败即停 —— 与手点按钮是**同一条**代码路径。

状态存哪
--------
`meta` 表（跨进程、免迁移）：`auto_harvest.enabled`（开关）与 `auto_harvest.state`
（`last_run_ms` / `fail_streak` / `cooldown_until` / `day` / `rounds`）。流水仍写 `harvest_log`
（幂等键 `crops-harvest:<op_time>:<item_id>:<field_id>`），所以自动收的和手收的能对上。

命令清单
--------
    python lover_auto.py                     # 看状态 + 排程（不发包）
    python lover_auto.py --list              # 只列排程：哪块地、什么作物、几点到点
    python lover_auto.py --run               # dry-run：算清这一轮要发什么（不发）
    python lover_auto.py --run --send        # 真发一轮（成熟了才发，没成熟什么都不做）
    python lover_auto.py --watch --send      # 常驻：每 20 秒看一次，到点就收
    python lover_auto.py --enable / --disable
    python lover_auto.py --selftest          # 离线自检（不发包）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import lover_actions as actions_mod  # noqa: E402  （预演 / 执行 / 回写 —— 单一实现）
import lover_db  # noqa: E402
import lover_tick as tick_mod  # noqa: E402  （本地计时：到期时刻）

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
DEFAULT_DB = paths.DB_PATH

META_ENABLED = "auto_harvest.enabled"      # "1" / "0"（缺省按「开」——用户明确要的功能）
META_STATE = "auto_harvest.state"          # JSON 字符串

ACTION_MATURE = {"id": "harvest.ripe", "params": {"include_due": True}}

# 闸门结论码
CODE_OK = "ok"
CODE_DISABLED = "disabled"
CODE_COOLDOWN = "cooldown"
CODE_DAILY_CAP = "daily_cap"
CODE_STALE = "stale_snapshot"
CODE_NOTHING = "nothing_due"
CODE_NO_DB = "no_db"
CODE_NOT_SENDABLE = "not_sendable"
CODE_WAREHOUSE_FULL = "warehouse_full"   # 仓库放不下（服务端会回 20007）

#: 失败信息里出现这些词 → 判为「容量类失败」：不是脚本/网络问题，而是仓库满。
#: 这类失败**不该进长冷却**（等再久也不会自己好），环境一变（腾出空间）就该立刻继续。
CAPACITY_HINTS = ("20007", "仓库已满", "仓库放不下", "仓库余量不足", "仓库空间",
                  "货仓已满", "货仓放不下", "货仓空间",
                  "barn_full", "storage_full", "仓库满了")


def is_capacity_error(message: object) -> bool:
    """这条失败是不是「仓库满了」这一类的（服务端 20007 / 客户端 barn_full）。"""
    text = str(message or "")
    return any(hint in text for hint in CAPACITY_HINTS)


@dataclass(frozen=True)
class Policy:
    """自动收获的频率纪律（数值都有注释，改之前先看理由）。"""

    min_interval_ms: int = 20_000        # 两轮之间至少 20 秒（防抖：同批不会被连收）
    # ↓ 这两个是**可选的**上限，默认 0 = 不限（2026-10-20 用户要求「收获不要设上限轮次」）。
    #   以前是 36 块 / 300 轮：超过 36 块就「其余下一轮」，用户看到的就是「收了一半」，
    #   而剩下的那一半不会自己送上门 —— 得盯着再点一次。成熟多少收多少才符合直觉。
    max_fields_per_round: int = 0        # 0 = 不限；>0 = 一轮最多收几块
    max_rounds_per_day: int = 0          # 0 = 不限；>0 = 一天最多几轮（兜底用）
    fail_base_ms: int = 120_000          # 失败退避基数
    # 失败退避上限：30 分钟太长了 —— 作物熟了干等半小时比多发一次请求更亏。
    # 10 分钟 + 每轮只发 1~3 条，仍然远低于「每秒刷」的脚本特征。
    fail_max_ms: int = 600_000
    # 容量类失败（20007 / 仓库满）的**软冷却**：等再久也不会自己好，先歇 1 分钟
    # 就够（还能顺便让用户有机会去清库存），不进「失败连击」的指数退避。
    fail_soft_ms: int = 60_000
    max_snapshot_age_ms: int = 300_000   # 快照比这旧 → 本轮不收，先走节流采集
    delay_between_batches: float = 2.0   # 相邻两条收获请求的间隔（秒）


DEFAULT_POLICY = Policy()


# ============================================================================
# 一、状态（meta 表，跨进程）
# ============================================================================

def _today(now_ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(int(now_ms) / 1000))


def read_state(store) -> dict:
    """读自动化状态（缺省给一份干净的）。"""
    raw = ""
    if store is not None:
        try:
            raw = store.get_meta(META_STATE) or ""
        except Exception:  # noqa: BLE001 —— 状态坏了不该让功能挂掉
            raw = ""
    state = {"last_run_ms": 0, "fail_streak": 0, "cooldown_until": 0,
             "day": "", "rounds": 0, "last_ok_ms": 0, "last_fields": 0,
             "last_fail_code": ""}
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                state.update({key: loaded[key] for key in state if key in loaded})
        except (json.JSONDecodeError, TypeError):
            pass
    return state


def write_state(store, state: dict) -> None:
    if store is None:
        return
    try:
        store.set_meta(META_STATE, json.dumps(state, ensure_ascii=False, sort_keys=True))
    except Exception:  # noqa: BLE001
        pass


def is_enabled(store) -> bool:
    """开关：默认**开**（用户要的功能）；`--disable` 或界面勾掉后为关。"""
    if store is None:
        return False
    try:
        value = store.get_meta(META_ENABLED)
    except Exception:  # noqa: BLE001
        return False
    return value is None or str(value) == "1"


def set_enabled(store, enabled: bool) -> None:
    if store is None:
        return
    store.set_meta(META_ENABLED, "1" if enabled else "0")


def cooldown_of(fail_streak: int, policy: Policy = DEFAULT_POLICY) -> int:
    """连续失败 n 次的冷却毫秒（n<=0 → 0）。"""
    if fail_streak <= 0:
        return 0
    wait = policy.fail_base_ms * (2 ** max(0, min(fail_streak, 10) - 1))
    return int(min(wait, policy.fail_max_ms))


# ============================================================================
# 二、排程（本地推算，不发包）
# ============================================================================

@dataclass
class Gate:
    """这一轮能不能自动收 —— 以及为什么。"""

    allowed: bool
    code: str
    message: str
    due: list = field(default_factory=list)      # list[tick_mod.Due]：已到点的地块
    next_due_ms: int | None = None
    wait_ms: int = 0
    snapshot_age_ms: int | None = None
    state: dict = field(default_factory=dict)
    need_refresh: bool = False
    stale: bool = False          # 快照旧但本地算得到期 → 按墙钟推算放行（need_refresh 仍为 True）


def schedule(store, *, now_ms: int | None = None) -> tuple[list["tick_mod.Due"], tick_mod.Snapshot]:
    """农田排程：`[(地块, 到期时刻), …]` + 快照信息（只读，不发包）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    dues, snap = tick_mod.scan(store, now_ms=now, kinds=(tick_mod.KIND_FIELD,))
    return dues, snap


def _capacity_filter(store, dues: list) -> tuple[list, list[str]]:
    """把「连一块都放不下」的作物摘出去 → `(还能收的到点项, 原因列表)`。

    口径三条，都是「谷仓满了以后自动化停了」的正面修法：

    * **按份数算，不按块数**：苹果/玫瑰/蜜桃/柠檬/可可果/茶叶/甜橙/芒果这 8 种
      作物每块产 3 份（配置表 `quantity=3`）。早先拿「块数」跟「剩余份数」比，
      满仓边缘时会一次多塞 3 倍 → 服务端整批 20007 → 自动收获进冷却。
    * **只摘装不下的那种作物，不整轮停下**（2026-10-19 用户反馈）：满的是茶叶，
      鸡蛋照样能收 —— 以前只要有一种放不下就整轮 Gate=False，表现就是
      「货仓一到上限，自动收获全停」；清完库存又「不够收全部」时还是全停。
    * **一种都放不下才算仓库满**：那时候 `gate()` 才报 `CODE_WAREHOUSE_FULL`。

    返回的 `dues` 已按原顺序过滤（不打乱到点顺序）。
    """
    import harvest_lover_crops as hv

    rows = {int(row["id"]): row for row in store.table_rows("farm_field")
            if row.get("id") is not None}
    # 先按作物汇总：容量是**每种道具**的（`warehouse_room` 按 item_id 算），
    # 所以「茶叶满了」只影响茶叶，不牵连别的作物。
    allowed_by_crop: dict[int, int] = {}      # crop → 还能收几块（-1 = 不知道容量）
    blocked: dict[int, str] = {}
    for item in dues:
        crop = (rows.get(int(item.id)) or {}).get("plant_item_id")
        try:
            crop = int(crop)
        except (TypeError, ValueError):
            continue
        if crop <= 0 or crop in allowed_by_crop:
            continue
        space = hv.warehouse_room(store, crop, category=1)
        if space is None:
            allowed_by_crop[crop] = -1        # 没有容量标量 → 不拦，交给服务端
            continue
        units = max(1, int(hv.crop_config(crop).get("quantity") or 1))
        fits = int(space["allowed"]) // units
        allowed_by_crop[crop] = fits
        if fits <= 0:
            blocked[crop] = (f"{hv.field_label(crop)} 现有 {space['used']}/{space['cap']}"
                             f"（每块要 {units} 份，剩 {space['allowed']} 份连一块都不够）")
    kept = [item for item in dues
            if allowed_by_crop.get(_crop_of(rows, item), -1) != 0]
    return kept, [blocked[c] for c in sorted(blocked)]


def _crop_of(rows: dict, item) -> int:
    """到点项 → 地块上的作物 ID（读不到就 0）。"""
    try:
        return int((rows.get(int(item.id)) or {}).get("plant_item_id") or 0)
    except (TypeError, ValueError):
        return 0


def _capacity_block(store, dues: list) -> str:
    """只回答「这些到点项**全都**放不下吗」→ 人话原因（空串 = 至少还能收一部分）。"""
    kept, blocked = _capacity_filter(store, dues)
    if kept or not blocked:
        return ""
    return ("仓库放不下，本轮先不收：" + "；".join(blocked)
            + " —— 先消耗/出售或升级仓库（腾出空间后会自动继续收；"
              "在游戏里清的库存，点右上角「⟳ 获取最新数据」可立刻恢复判断）")


def gate(store, *, now_ms: int | None = None, policy: Policy | None = None,
         enabled: bool | None = None) -> Gate:
    """**能不能收**：开关 → 快照新鲜度 → 冷却 → 日上限 → 有没有到点的地块。"""
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    if store is None:
        return Gate(False, CODE_NO_DB, "没有可用数据库：自动收获需要库来回写与记录流水", state={})
    use = is_enabled(store) if enabled is None else bool(enabled)
    state = read_state(store)
    if state.get("day") != _today(now):
        state["day"], state["rounds"] = _today(now), 0
    dues, snap = schedule(store, now_ms=now)
    ready = [item for item in dues if item.due_ms <= now]
    next_due = min([item.due_ms for item in dues if item.due_ms > now], default=None)
    base = {"state": state, "due": ready, "next_due_ms": next_due,
            "snapshot_age_ms": snap.age_ms(now)}

    if not use:
        return Gate(False, CODE_DISABLED, "自动收获已关闭（`--enable` 或界面勾上开关）", **base)
    if policy.max_rounds_per_day > 0 and int(state.get("rounds") or 0) >= policy.max_rounds_per_day:
        return Gate(False, CODE_DAILY_CAP,
                    f"今天自动收获已跑 {state['rounds']} 轮，达到上限 "
                    f"{policy.max_rounds_per_day} 轮（明天再来；这已经是兜底保护）", **base)
    cooldown_until = int(state.get("cooldown_until") or 0)
    if cooldown_until > now:
        # 容量类失败的特殊处理：上一轮是因为「仓库满」被拒的，现在库里的容量已经腾出来了
        # （用户出售/消耗了，或刚采集过），就别再盲等退避 —— 环境变了，冷却作废。
        # 这是「清了库存后自动化没及时恢复」的直接修法：以前一律等退避到点（最长 10 分钟）。
        # `last_fail_code` 为空也要放行一次：那是旧版本写的状态（当时还没这个分类），
        # 否则升级后的第一次满仓仍然会被老冷却卡住。
        thaw_code = state.get("last_fail_code") in ("", CODE_WAREHOUSE_FULL)
        if thaw_code and ready and _capacity_block(store, ready) == "":
            state["cooldown_until"] = 0
            state["fail_streak"] = 0
            state["last_fail_code"] = ""
            write_state(store, state)
        else:
            return Gate(False, CODE_COOLDOWN,
                        f"上次失败还在冷却：还要等 {(cooldown_until - now) // 1000} 秒"
                        f"（连续失败 {state.get('fail_streak', 0)} 次）",
                        wait_ms=cooldown_until - now, **base)
    since_last = (now - int(state.get("last_run_ms") or 0)) if state.get("last_run_ms") else None
    if since_last is not None and since_last < policy.min_interval_ms:
        return Gate(False, CODE_COOLDOWN,
                    f"距上一轮只过了 {since_last // 1000} 秒（要求 ≥ "
                    f"{policy.min_interval_ms // 1000} 秒）—— 防抖，等一下",
                    wait_ms=policy.min_interval_ms - since_last, **base)
    age = snap.age_ms(now)
    stale = age > policy.max_snapshot_age_ms
    if not ready:
        if stale:
            # 快照旧 + 本地一个到点的都没有：那多半是「我们不知道」的状态
            # （游戏里种/收了、或者采集停了），只能先取数据。
            return Gate(False, CODE_STALE,
                        f"快照已 {tick_mod.human_ms(age)} 旧，本地也没算到该收的地块 —— "
                        "先按节流取一次最新数据"
                        "（拿过期快照去收容易「收了个空气」）",
                        need_refresh=True, **base)
        message = ("当前没有成熟地块" if next_due is None
                   else f"还没有成熟的：下一个 {tick_mod.human_ms(next_due - now)} 后到点")
        return Gate(False, CODE_NOTHING, message, **base)
    # ⚠ 2026-10-17 修：以前「快照旧」是**一律拒收**，于是采集配额一打光
    # （当时上限是 24 小时 60 次、实际 5 分钟一次 → 7 小时用尽），
    # 快照停在两小时前，农田就再也收不了，看起来像功能坏了。
    # 但**收获请求只需要地块 id + 签名，根本不需要快照**；本地有 plant_time/left_time
    # 就能按墙钟准确推算到期。所以：本地算得到期的，照样收，只是顺手安排一次对齐。
    stale_note = (f"｜⚠ 快照已 {tick_mod.human_ms(age)} 旧，按本地计时推算"
                  if stale else "")
    # 0 = 不限：成熟的全都收（2026-10-20 用户要求）；>0 时才是「每轮最多几块」
    fields = (list(ready) if policy.max_fields_per_round <= 0
              else ready[:policy.max_fields_per_round])
    # 仓库余量：装不下的**那种作物**先跳过，别的照收（2026-10-19 用户反馈）
    # 只有「一种都放不下」才算仓库满 —— 服务端会整批 20007（2026-10-17 实测）。
    fields, blocked = _capacity_filter(store, fields)
    if not fields:
        reason = "；".join(blocked) or "仓库余量不足"
        return Gate(False, CODE_WAREHOUSE_FULL,
                    f"仓库放不下，本轮先不收：{reason} —— 先消耗/出售或升级仓库"
                    "（腾出空间后会自动继续收；在游戏里清的库存，"
                    "点右上角「⟳ 获取最新数据」可立刻恢复判断）",
                    need_refresh=True, **base)
    skipped = f"｜仓库放不下的先跳过：{'；'.join(blocked)}" if blocked else ""
    more = len(ready) - len(fields)
    return Gate(True, CODE_OK,
                f"{len(ready)} 块成熟，本轮收 {len(fields)} 块"
                + (f"（其余 {more} 块下一轮）" if policy.max_fields_per_round > 0 and more > 0 else "")
                + stale_note + skipped,
                need_refresh=stale, stale=stale, **base)


def mark_run(store, *, ok: bool, now_ms: int | None = None, fields: int = 0,
             note: str = "", code: str = "", policy: Policy | None = None) -> dict:
    """记一轮结果（成功清失败连击，失败按次数退避）。返回新状态。

    `code` 是失败分类：`CODE_WAREHOUSE_FULL`（或调用方按 `is_capacity_error()`
    判出来的容量类错误）走**软冷却** —— 只歇 `fail_soft_ms`（1 分钟）、
    **不累计失败连击**。理由：仓库满不是脚本/网络问题，等再久也不会自己好；
    硬退避只会让「清完库存」之后还白等好几分钟。`gate()` 里还会在空间腾出时
    直接把软冷却作废。
    """
    use = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    state = read_state(store)
    if state.get("day") != _today(now):
        state["day"], state["rounds"] = _today(now), 0
    state["last_run_ms"] = now
    state["rounds"] = int(state.get("rounds") or 0) + 1
    if ok:
        state["fail_streak"] = 0
        state["cooldown_until"] = 0
        state["last_fail_code"] = ""
        state["last_ok_ms"] = now
        state["last_fields"] = int(fields or 0)
    elif code == CODE_WAREHOUSE_FULL:
        state["cooldown_until"] = now + int(use.fail_soft_ms)
        state["last_fail_code"] = CODE_WAREHOUSE_FULL
    else:
        state["fail_streak"] = int(state.get("fail_streak") or 0) + 1
        state["cooldown_until"] = now + cooldown_of(state["fail_streak"], use)
        state["last_fail_code"] = code or "error"
    if note:
        state["last_note"] = note
    write_state(store, state)
    return state


# ============================================================================
# 三、执行一轮（走操作层同一条路径）
# ============================================================================

def build_preview(ctx):
    """用操作层算预演（`harvest.ripe` + **含已到期**：本地计时就是按墙钟推的）。"""
    return actions_mod.build_preview(ctx, dict(ACTION_MATURE))


def run_once(db_path: Path | str | None = None, *, store=None, ctx=None, sender=None,
             dry_run: bool = False, now_ms: int | None = None,
             policy: Policy | None = None, enabled: bool | None = None,
             delay: float | None = None) -> dict:
    """跑一轮自动收获 → `{ran, code, message, preview, outcome, gate}`（不发就 `ran=False`）。"""
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    own_store = False
    if store is None:
        store = lover_db.Store(Path(db_path) if db_path else DEFAULT_DB)
        own_store = True
    try:
        g = gate(store, now_ms=now, policy=policy, enabled=enabled)
        if not g.allowed:
            return {"ran": False, "code": g.code, "message": g.message,
                    "preview": None, "outcome": None, "gate": g}
        own_ctx = ctx is None
        if ctx is None:
            ctx = actions_mod.load_context(store=store)
        try:
            preview = build_preview(ctx)
        except SystemExit as exc:            # 取不到凭证之类
            if own_ctx:
                ctx.close()
            return {"ran": False, "code": CODE_NOT_SENDABLE, "message": str(exc).strip(),
                    "preview": None, "outcome": None, "gate": g}
        if not preview.sendable:
            if own_ctx:
                ctx.close()
            reason = "；".join(preview.problems) or "没有可发的请求"
            return {"ran": False, "code": CODE_NOT_SENDABLE, "message": reason,
                    "preview": preview, "outcome": None, "gate": g}
        if dry_run:
            if own_ctx:
                ctx.close()
            return {"ran": False, "code": "dry_run", "message": f"预演：{preview.title}",
                    "preview": preview, "outcome": None, "gate": g}
        outcome = actions_mod.execute(preview, ctx, sender=sender,
                                      delay=policy.delay_between_batches if delay is None else delay)
        fields = sum(len(getattr(target, "rows", []) or []) for target in (preview.targets or []))
        mark_run(store, ok=bool(outcome.ok), now_ms=now, fields=fields,
                 note=("自动收获成功" if outcome.ok else "自动收获失败"))
        if own_ctx:
            ctx.close()
        return {"ran": True, "code": "done" if outcome.ok else "failed",
                "message": outcome.summary(), "preview": preview, "outcome": outcome, "gate": g}
    finally:
        if own_store:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


# ============================================================================
# 四、命令行
# ============================================================================

def open_store(db_path: Path):
    return lover_db.Store(Path(db_path))


def describe(store, *, now_ms: int | None = None, policy: Policy | None = None) -> str:
    """状态 + 排程的一页速览（CLI 与界面共用口径）。"""
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    dues, snap = schedule(store, now_ms=now)
    ready = [item for item in dues if item.due_ms <= now]
    g = gate(store, now_ms=now, policy=policy)
    state = read_state(store)
    lines = [
        f"自动收获：{'开' if is_enabled(store) else '关'} ｜ {snap.describe(now)}",
        f"排程：{len(dues)} 块在计时 ｜ 已到点 {len(ready)} 块"
        + (f" ｜ 下一个 {tick_mod.human_ms(g.next_due_ms - now)} 后" if g.next_due_ms else ""),
        f"本轮判定：{'✓ 可以收' if g.allowed else '⏳ 先不收'} —— {g.message}",
        (f"今日已跑 {state.get('rounds', 0)}/{policy.max_rounds_per_day} 轮"
         if policy.max_rounds_per_day > 0
         else f"今日已跑 {state.get('rounds', 0)} 轮（不设上限）")
        + f" ｜ 连续失败 {state.get('fail_streak', 0)} 次",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="农田自动收获：成熟即收（默认 dry-run）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 文件路径")
    parser.add_argument("--list", action="store_true", help="只列排程（哪块地、什么作物、何时到点）")
    parser.add_argument("--run", action="store_true", help="跑一轮（不加 --send 就是 dry-run）")
    parser.add_argument("--send", action="store_true", help="真发（服务端受理才回写）")
    parser.add_argument("--watch", action="store_true",
                        help="常驻：每 --interval 秒看一次，成熟了就收（需配 --send 才真发）")
    parser.add_argument("--interval", type=float, default=20.0, help="常驻模式的心跳秒数（默认 20）")
    parser.add_argument("--enable", action="store_true", help="打开自动收获开关（落库，跨进程生效）")
    parser.add_argument("--disable", action="store_true", help="关闭自动收获开关")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = open_store(Path(args.db))
    try:
        if args.enable or args.disable:
            set_enabled(store, bool(args.enable) and not args.disable)
            print(f"自动收获：{'已打开' if is_enabled(store) else '已关闭'}")
            if not args.run and not args.watch:
                return 0

        now = int(time.time() * 1000)
        dues, snap = schedule(store, now_ms=now)
        if args.json:
            payload = {"enabled": is_enabled(store), "snapshot": asdict(snap),
                       "state": read_state(store),
                       "gate": {k: v for k, v in asdict(gate(store, now_ms=now)).items()
                                if k not in ("due", "state")},
                       "schedule": [{"field_id": item.id, "label": item.label,
                                     "due_ms": item.due_ms, "left_ms": item.due_ms - now,
                                     "ready": item.due_ms <= now} for item in dues]}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        print(describe(store, now_ms=now))
        if args.list:
            if not dues:
                print("\n（排程为空：没有正在生长的作物）")
            else:
                print("\n排程（按到点时间排序）：")
                for item in dues:
                    mark = "✓ 已到点" if item.due_ms <= now else \
                        f"还有 {tick_mod.human_ms(item.due_ms - now)}"
                    print(f"  · {item.label} ｜ 到点 "
                          f"{time.strftime('%H:%M:%S', time.localtime(item.due_ms / 1000))}"
                          f" ｜ {mark}")
            return 0

        if not (args.run or args.watch):
            print("\n提示：加 --run 跑一轮（dry-run），加 --run --send 真收，"
                  "或 --watch --send 常驻自动收。")
            return 0

        rounds = 0
        while True:
            result = run_once(store=store, dry_run=not args.send)
            rounds += 1
            stamp = time.strftime("%H:%M:%S")
            if result["ran"]:
                print(f"[{stamp}] {result['message']}")
                outcome = result["outcome"]
                for line in outcome.lines:
                    print("   " + line)
            else:
                print(f"[{stamp}] 不做：{result['message']}")
                preview = result.get("preview")
                if preview is not None and preview.requests:
                    print(f"   这一轮本来会发 {len(preview.requests)} 条请求：")
                    for entry in preview.requests:
                        print(f"   ── {entry['label']}")
                        print(f"      {entry['body'][:160]}…")
            if not args.watch:
                return 0 if (result["code"] in ("done", "dry_run", CODE_NOTHING,
                                                CODE_COOLDOWN, CODE_STALE)) else 1
            time.sleep(max(2.0, float(args.interval)))
    except KeyboardInterrupt:
        print("\n已停止（Ctrl+C）。")
        return 0
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


# ============================================================================
# 五、离线自检
# ============================================================================

def selftest() -> int:
    """自检：排程推算 / 种植成功才排程 / 到点才收 / 防抖 / 退避 / 日上限 / 回写（不发包）。"""
    import tempfile

    import plant_lover_crops as pl

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    tmp = Path(tempfile.mkdtemp(prefix="lover_auto_selftest_"))
    try:
        # 一份「两块地」的最小快照：仓库有货、金币够，够种就行
        now = 1792200000000
        snap_ms = now - 30_000
        doc = {"result": 1, "messages": [
            {"op_time": snap_ms, "msg_type": 2,
             "fields": [
                 {"id": 7001, "x": 1, "y": 1, "plant_item_id": -1, "plant_time": -1},
                 {"id": 7002, "x": 2, "y": 1, "plant_item_id": -1, "plant_time": -1},
             ],
             "gold_coin": 500, "level": 10},
            {"op_time": snap_ms, "msg_type": 3, "warehouses": [
                {"category": 1, "items": [{"item_id": 201001, "count": 50}]}]},
        ]}
        store = lover_db.Store(tmp / "auto.sqlite3")
        store.save_snapshot(doc, {"note": "selftest"}, source="selftest", kind="selftest")
        with store._lock, store._conn:                       # noqa: SLF001 —— 固定基准时刻
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (snap_ms,))  # noqa: SLF001

        # --- 默认开着（用户要的功能），空地块没有排程 ---
        check("默认开关是「开」", is_enabled(store))
        dues, snap = schedule(store, now_ms=now)
        check("空地块不进排程", dues == [], str(dues))
        g = gate(store, now_ms=now)
        check("没有作物 → 闸门说「没有成熟的」",
              not g.allowed and g.code == CODE_NOTHING, g.message)

        # --- 种植**成功** → 排程出现在「op_time + left_time」 ---
        plant_resp = {"result": 1, "messages": [
            {"item_id": 201001, "op_time": now, "msg_type": 5, "farmlands": [
                {"id": 7001, "left_time": 120000, "plant_source": 1, "x": 1, "y": 1},
                {"id": 7002, "left_time": 120000, "plant_source": 1, "x": 2, "y": 1},
            ]},
        ]}
        report = pl.apply_plant_response(store, plant_resp, item_id=201001)
        check("种植成功并回写", report.ok and report.applied, report.summary())
        # 种植时刻是 now、生长 2 分钟 → 到期 = now + 120000（**与快照新旧无关**：
        # 快照是 30 秒前的，旧算法会算成 snap+120s，比真实成熟早 30 秒）
        dues, _ = schedule(store, now_ms=now)
        check("种植成功后就排上了：2 块地", len(dues) == 2, str(len(dues)))
        check("到期时刻 = 种植时刻 + 生长时长（快照再旧也不影响到期）",
              all(item.due_ms == now + 120000 for item in dues),
              str([item.due_ms for item in dues]))
        check("还没到点 → 闸门不放行",
              not gate(store, now_ms=now).allowed, gate(store, now_ms=now).message)

        # --- 种植**失败**（result != 1）不会进排程 ---
        before = len(schedule(store, now_ms=now)[0])
        failed = pl.apply_plant_response(store, {"result": 0, "messages": []}, item_id=201001)
        check("种植失败 → 不回写", not failed.ok and not failed.applied, failed.summary())
        check("种植失败 → 排程不变（失败的地块不会混进来）",
              len(schedule(store, now_ms=now)[0]) == before)

        # --- 到点 → 闸门放行 + 预演里有那两块地 ---
        due_ms = now + 120000
        ok_gate = gate(store, now_ms=due_ms + 1000)
        check("到点后闸门放行", ok_gate.allowed and ok_gate.code == CODE_OK, ok_gate.message)
        check("闸门列出 2 块到点", len(ok_gate.due) == 2, str(len(ok_gate.due)))

        # dry-run：只出预演，不发包、不动库
        dry = run_once(store=store, dry_run=True, now_ms=due_ms + 1000)
        check("dry-run 不执行（ran=False，但有预演）",
              not dry["ran"] and dry["preview"] is not None and dry["preview"].sendable,
              dry["message"])
        check("预演里是 2 块小麦一条请求",
              len(dry["preview"].requests) == 1
              and "item_id=201001" in dry["preview"].requests[0]["body"],
              dry["preview"].requests[0]["body"][:120])
        check("dry-run 没动库（地块还种着）",
              len(schedule(store, now_ms=due_ms + 1000)[0]) == 2)

        # --- 真收（注入假 sender）：回写 + 排程清空 + 状态落库 ---
        def fake_harvest(batch, **kwargs):
            ts = batch.ts
            body = {"result": 1, "messages": [
                {"warehouses": [{"category": 1, "items_inc": [
                    {"item_id": batch.target.item_id, "count": len(batch.target.rows)}]}],
                 "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
                {"op_time": ts, "ids": batch.target.ids, "msg_type": 6, "adAccelerate": 0},
                {"op_time": ts, "exp_inc": 2 * len(batch.target.rows), "msg_type": 103,
                 "farm_id": "SELFTEST"},
            ]}
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            out = tmp / f"crops-harvest-{ts}-{batch.target.item_id}.resp.txt"
            out.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), out, out

        ran = run_once(store=store, sender=fake_harvest, now_ms=due_ms + 1000)
        check("到点真收：执行成功", ran["ran"] and ran["outcome"].ok, ran["message"])
        check("回写后地块变空、排程清空",
              schedule(store, now_ms=due_ms + 2000)[0] == [],
              str([(d.id, d.due_ms) for d in schedule(store, now_ms=due_ms + 2000)[0]]))
        check("收获流水入账 2 条", len(store.harvest_log(limit=10)) == 2,
              str(len(store.harvest_log(limit=10))))
        state = read_state(store)
        check("状态落库：本轮时间/轮次/失败清零",
              state["last_run_ms"] == due_ms + 1000 and state["rounds"] == 1
              and state["fail_streak"] == 0, str(state))

        # --- 防抖：紧接着再来一轮 → 不收（且不发包）---
        calls = {"n": 0}

        def counting(batch, **kwargs):
            calls["n"] += 1
            raise AssertionError("这一轮不该发")

        again = run_once(store=store, sender=counting, now_ms=due_ms + 5000)
        check("刚收完 5 秒内再跑：被判防抖挡住、一条不发",
              not again["ran"] and calls["n"] == 0
              and again["code"] in (CODE_COOLDOWN, CODE_NOTHING), again["message"])

        # --- 失败退避：造一块新成熟的，sender 抛异常 → 冷却生效 ---
        # 真实种植响应的 left_time 就是**满生长时长**（种下去那一刻），所以这里也用 120000；
        # 到期时刻 = 种植时刻 + 生长（锚点是绝对时刻，不掺快照基准）。
        plant_op = due_ms + 10_000
        plant_resp2 = {"result": 1, "messages": [
            {"item_id": 201001, "op_time": plant_op, "msg_type": 5, "farmlands": [
                {"id": 7001, "left_time": 120000, "plant_source": 1, "x": 1, "y": 1}]}]}
        pl.apply_plant_response(store, plant_resp2, item_id=201001)
        ripe_ms = plant_op + 120000 + 5000

        def boom(batch, **kwargs):
            raise OSError("SELFTEST 断网")

        bad = run_once(store=store, sender=boom, now_ms=ripe_ms)
        check("发包异常 → 这一轮记为失败", bad["ran"] and not bad["outcome"].ok, bad["message"])
        st = read_state(store)
        check("失败后进入冷却（fail_streak=1、cooldown 120 秒）",
              st["fail_streak"] == 1 and st["cooldown_until"] == ripe_ms + 120_000, str(st))
        blocked = gate(store, now_ms=ripe_ms + 1000)
        check("冷却期内闸门明确拒绝并给出等待时长",
              not blocked.allowed and blocked.code == CODE_COOLDOWN and blocked.wait_ms > 0,
              blocked.message)

        # --- 日上限 ---
        cap_policy = Policy(max_rounds_per_day=1)
        capped = gate(store, now_ms=ripe_ms + 10 * 60 * 1000, policy=cap_policy)
        check("日上限生效（今天已跑满 → 拒绝）",
              not capped.allowed and capped.code == CODE_DAILY_CAP, capped.message)

        # --- 不设轮次 / 块数上限（2026-10-20 用户要求：「农田收获不要设置上限轮次」）---
        check("默认不设上限：每轮块数与每日轮次都是 0（= 不限）",
              DEFAULT_POLICY.max_fields_per_round == 0
              and DEFAULT_POLICY.max_rounds_per_day == 0,
              f"{DEFAULT_POLICY.max_fields_per_round} / {DEFAULT_POLICY.max_rounds_per_day}")
        st_wide = read_state(store)
        st_wide.update({"day": _today(ripe_ms + 3600 * 1000), "rounds": 999,
                        "cooldown_until": 0, "fail_streak": 0})
        write_state(store, st_wide)
        wide = gate(store, now_ms=ripe_ms + 3600 * 1000)
        check("已经跑过 999 轮也不拦（默认没有日上限）",
              wide.code != CODE_DAILY_CAP, wide.message)
        check("describe 写「不设上限」而不是「/0 轮」",
              "不设上限" in describe(store, now_ms=ripe_ms + 3600 * 1000),
              describe(store, now_ms=ripe_ms + 3600 * 1000).splitlines()[-1])
        # --- 开关 ---
        set_enabled(store, False)
        off = gate(store, now_ms=ripe_ms + 10 * 60 * 1000)
        check("关掉开关 → 一律不收", not off.allowed and off.code == CODE_DISABLED, off.message)
        check("关掉后 run_once 也不发包",
              not run_once(store=store, sender=counting, now_ms=ripe_ms + 10 * 60 * 1000)["ran"])
        set_enabled(store, True)
        check("重新打开开关后恢复（开关落库、跨进程）", is_enabled(store))

        # --- 快照旧：有到点 → 照样收（收获不需要快照）；没到点 → 才要求先刷新 ---
        # 2026-10-17 事故：采集配额 7 小时被打光 → 快照停 2 小时 → 以前整轮拒收，
        # 农田看起来「不能收获了」。但收获请求只要地块 id + 签名，本地 plant_time 就够。
        fresh_policy = Policy(max_snapshot_age_ms=60_000)
        stale = gate(store, now_ms=ripe_ms + 3 * 3600 * 1000, policy=fresh_policy)
        check("快照旧但有成熟地块 → 照收，并标记「按本地计时推算」",
              stale.allowed and stale.code == CODE_OK and stale.stale
              and stale.need_refresh and "本地计时推算" in stale.message,
              stale.message)
        with store._lock, store._conn:            # noqa: SLF001 —— 自检：把地全清空
            store._conn.execute("UPDATE farm_field SET plant_item_id = -1, left_time = 0 "  # noqa: SLF001
                                "WHERE snapshot_id = (SELECT id FROM snapshot WHERE is_current = 1)")
        stale_empty = gate(store, now_ms=ripe_ms + 3 * 3600 * 1000, policy=fresh_policy)
        check("快照旧 + 本地也一个都没到点 → 仍要求先刷新",
              not stale_empty.allowed and stale_empty.code == CODE_STALE
              and stale_empty.need_refresh, stale_empty.message)
        pl.apply_plant_response(store, plant_resp2, item_id=201001)     # 复原，后面的用例还要用

        # --- 仓库满 → 暂停；但「清了库存」要能立刻恢复（2026-10-17 用户反馈）---
        # ① 每块产 3 份的作物（205001 苹果）剩 2 份空间 → 连一块都不够，闸门拦；
        # ② 容量类失败只软退避 1 分钟、**不累计**失败连击（等再久也不会自己好）；
        # ③ 空间一腾出来，哪怕软冷却还没过点，闸门也立刻放行。
        cap_now = now + 6 * 3600 * 1000
        grow_ms = int(tick_mod.crop_produce_ms(205001) or 57_600_000)   # 苹果 16 小时
        cap_doc = {"result": 1, "messages": [
            {"op_time": cap_now - 1000, "msg_type": 2,
             "fields": [{"id": 7201, "x": 1, "y": 1, "plant_item_id": 205001,
                         "plant_time": cap_now - grow_ms - 10_000, "left_time": 0}],
             "gold_coin": 500, "level": 40, "crops_capacity": 75, "goods_capacity": 75},
            {"op_time": cap_now - 1000, "msg_type": 3, "warehouses": [
                {"category": 1, "items": [{"item_id": 205001, "count": 72}]}]},
        ]}
        cap_store = lover_db.Store(tmp / "cap.sqlite3")
        cap_store.save_snapshot(cap_doc, {"note": "selftest-cap"},
                                source="selftest", kind="selftest")
        with cap_store._lock, cap_store._conn:               # noqa: SLF001 —— 固定基准时刻
            cap_store._conn.execute("UPDATE snapshot SET taken_ms = ?", (cap_now - 1000,))  # noqa: SLF001

        full = gate(cap_store, now_ms=cap_now)
        check("仓库只剩 2 份（每块要 3 份）→ 闸门判「仓库满」而不是硬发",
              not full.allowed and full.code == CODE_WAREHOUSE_FULL, full.message)
        check("仓库满时也要求补采集（否则清库存永远发现不了）",
              full.need_refresh is True)

        soft = mark_run(cap_store, ok=False, code=CODE_WAREHOUSE_FULL,
                        note="服务端 20007 仓库已满", now_ms=cap_now)
        check("容量类失败：软冷却 1 分钟、不累计失败连击",
              soft["fail_streak"] == 0
              and soft["cooldown_until"] == cap_now + DEFAULT_POLICY.fail_soft_ms
              and soft["last_fail_code"] == CODE_WAREHOUSE_FULL, str(soft))
        still = gate(cap_store, now_ms=cap_now + 1000)
        check("空间还不够时软冷却照样拦（不空跑发包）",
              not still.allowed and still.code == CODE_COOLDOWN, still.message)

        # 用户清库存（卖掉那 72 份苹果）→ 库一变，下一次心跳就该恢复
        cap_store.update_row("farm_warehouse_item", {"category": 1, "item_id": 205001},
                             {"count": 0}, endpoint="selftest", status="applied",
                             note="自检：清库存")
        thawed = gate(cap_store, now_ms=cap_now + 25_000)
        check("清完库存：软冷却立即作废、闸门马上放行（不用等 1 分钟）",
              thawed.allowed and read_state(cap_store)["cooldown_until"] == 0,
              thawed.message)
        check("is_capacity_error 认 20007 / 仓库满，不误判网络错误",
              is_capacity_error("result=20007 仓库已满，请升级仓库")
              and is_capacity_error("barn_full")
              and not is_capacity_error("SELFTEST 断网"))

        # --- 仓库只满一种作物 → 别的照收（2026-10-19 用户反馈）---
        # 以前只要有一种放不下就整轮停：满的是苹果，小麦明明还能收，也一起停了。
        mix_store = lover_db.Store(tmp / "mix.sqlite3")
        mix_doc = {"result": 1, "messages": [
            {"op_time": cap_now - 1000, "msg_type": 2,
             "fields": [{"id": 7301, "x": 1, "y": 1, "plant_item_id": 205001,
                         "plant_time": cap_now - grow_ms - 10_000, "left_time": 0},
                        {"id": 7302, "x": 2, "y": 1, "plant_item_id": 201001,
                         "plant_time": cap_now - int(tick_mod.crop_produce_ms(201001)) - 10_000,
                         "left_time": 0}],
             "gold_coin": 500, "level": 40, "crops_capacity": 75, "goods_capacity": 75},
            {"op_time": cap_now - 1000, "msg_type": 3, "warehouses": [
                {"category": 1, "items": [{"item_id": 205001, "count": 72},
                                          {"item_id": 201001, "count": 0}]}]},
        ]}
        mix_store.save_snapshot(mix_doc, {"note": "selftest-mix"},
                                source="selftest", kind="selftest")
        with mix_store._lock, mix_store._conn:               # noqa: SLF001
            mix_store._conn.execute("UPDATE snapshot SET taken_ms = ?", (cap_now - 1000,))  # noqa: SLF001
        mixed_gate = gate(mix_store, now_ms=cap_now)
        check("苹果放不下、小麦放得下 → 仍然放行（只跳过苹果）",
              mixed_gate.allowed and mixed_gate.code == CODE_OK, mixed_gate.message)
        check("说明里点出「仓库放不下的先跳过」并只算能收的那块",
              "先跳过" in mixed_gate.message and "本轮收 1 块" in mixed_gate.message,
              mixed_gate.message)
        kept_fields, blocked_notes = _capacity_filter(mix_store, mixed_gate.due)
        check("过滤后只剩小麦那块到点项", len(kept_fields) == 1
              and int(kept_fields[0].id) == 7302, str([f.id for f in kept_fields]))
        check("被跳过的那一种作物有明确原因（苹果 + 现有一/上限）",
              len(blocked_notes) == 1 and "苹果" in blocked_notes[0], str(blocked_notes))
        check("清单为空时不产生「跳过」文案（没有到点项 ≠ 仓库满）",
              _capacity_block(mix_store, []) == "")
        mix_store.close()

        # --- 排程文本给人看 ---
        text = describe(store, now_ms=ripe_ms)
        check("describe 里能看到开关/排程/本轮判定/今日轮次",
              all(key in text for key in ("自动收获：", "排程：", "本轮判定：", "今日已跑")),
              text.splitlines()[0] if text else "")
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

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 纪律：两轮 ≥ "
          f"{DEFAULT_POLICY.min_interval_ms // 1000}s、不设轮次/块数上限、"
          f"失败退避 {DEFAULT_POLICY.fail_base_ms // 1000}s×2^n")
    for failure in failures:
        print(f"  ✗ {failure}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
