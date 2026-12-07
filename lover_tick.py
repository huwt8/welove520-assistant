#!/usr/bin/env python3
"""恋人空间 —— **本地计时**：把「还有多久到期」全部算清楚，一个包都不发。

为什么要有这个模块
==================
游戏里所有计时本质上是**服务端给一个剩余量 + 一个报文时刻**，剩下的全靠本地时钟推：

| 对象 | 库里存的东西 | 本地推算的到期时刻 |
|---|---|---|
| 农田作物 | `farm_field.left_time`（**写入那一刻**的剩余毫秒） | `plant_time + 配置生长`（缺 `plant_time` 才用 `snapshot.taken_ms + left_time`） |
| 工厂产品 | `farm_factory_product.produce_start_time` | `produce_start_time + 配置 time_produce`（缺了才用 `snapshot.taken_ms + left_time`） |
| 养殖动物 | `farm_yard_animal.last_feed_time` | `last_feed_time + 产物 time_produce×1000`（**绝对时间戳，与快照无关，最准**） |

于是看板不需要频繁发包也能「及时」：**秒级本地倒计时**驱动界面重算（成熟 / 完工 / 可收），
只有真正需要服务端真相时（到期了、要写操作了）才走 `lover_pace.py` 节流后的采集。

`left_time` 的三条硬口径（都是实测校准过的，别混）
--------------------------------------------------
* **作物**：`left_time` 是**写入那一刻**的剩余毫秒（快照可能几十分钟前）→ 绝对到期用
  `plant_time + 生长` 反推，`taken_ms + left_time` 只是没有 `plant_time` 时的兜底。
  负数 = 早已到期（该收了）。空地没有这个键。
* **工厂产品**：`left_time` 同样是「采样那一刻」的相对量，**不会自己走**。可靠的是
  `produce_start_time`（队列第二锅给的是**未来**开工时刻）→ `start + 配置时长`；
  只用 `left_time` 就会出现「早该出炉却永远显示在产」（自动收工厂空转的真根因）。
* **动物**：`left_time = last_feed_time + 产出时长 − now`（剩余量，可为负），
  且 `last_feed_time = -1`（TEMP_TIME）= 从没喂过（空闲可喂）。所以动物的到期时刻直接由
  `last_feed_time + 产出时长` 算，**不用** `taken_ms`。
* 快照越旧，推算误差越大（服务端可能已经推进过状态）：`freshness()` 会把「龄」标出来，
  超过阈值就建议刷新，而不是假装还准。

命令清单
--------
    python lover_tick.py                    # 到期清单 + 下一个到期 + 快照新鲜度
    python lover_tick.py --kind field       # 只看农田（field / factory / animal）
    python lover_tick.py --due-only         # 只看**已经**到期的
    python lover_tick.py --wait 60          # 退出码语义化：60 秒内有到期 → 0，否则 3
    python lover_tick.py --json             # 机器可读（给定时器/脚本用）
    python lover_tick.py --selftest         # 离线自检（不发包）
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

import catalog  # noqa: E402
import credentials  # noqa: E402

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
DEFAULT_DB = paths.DB_PATH

KIND_FIELD = "field"
KIND_FACTORY = "factory"
KIND_ANIMAL = "animal"
KINDS = (KIND_FIELD, KIND_FACTORY, KIND_ANIMAL)
KIND_LABELS = {KIND_FIELD: "农田", KIND_FACTORY: "工厂", KIND_ANIMAL: "养殖"}

# 快照新鲜度阈值：超过就明确提示「推算已不可靠，该刷新」
FRESH_WARN_MS = 10 * 60 * 1000       # 10 分钟
FRESH_STALE_MS = 30 * 60 * 1000      # 30 分钟
DEFAULT_WAIT_SECONDS = 60.0


# ============================================================================
# 一、配置小工具（生长/产出时长一律查配置表，不写死）
# ============================================================================

def _num(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _raw(item_id: object) -> dict:
    entry = catalog.get_catalog().entry(item_id)
    return dict((entry or {}).get("raw_config") or {})


def label_of(item_id: object) -> str:
    """`201001 小麦` / `9362689331`（查不到就只给 ID，绝不编名字）。"""
    name = catalog.get_catalog().name(item_id)
    return f"{item_id} {name}" if name else str(item_id)


def crop_produce_ms(item_id: object) -> int | None:
    """作物生长毫秒（作物配置表 `time_produce` 是**秒**）。"""
    raw = _raw(item_id)
    if not raw:
        return None
    try:
        seconds = float(raw.get("time_produce") or 0)
    except (TypeError, ValueError):
        return None
    return int(seconds * 1000) or None


def animal_produce_ms(animal_item_id: object) -> int | None:
    """动物产出毫秒：物种 → 产物 → `time_produce`。

    链路与客户端 `getProduct(animal.animal_item_id).time_produce` 一致
    （104001 母鸡 → 202001 鸡蛋 → 1200s）。
    """
    raw = _raw(animal_item_id)
    if not raw or int(raw.get("type") or 0) != 104:
        return None
    product_id = _num(raw.get("animal_item_id"))
    product_raw = _raw(product_id) if product_id else {}
    try:
        seconds = float(product_raw.get("time_produce") or 0)
    except (TypeError, ValueError):
        return None
    return int(seconds * 1000) or None


def stamp_text(value: object) -> str:
    """毫秒时间戳 → `11:07:22`（拿不到/<=0 就给「—」）。"""
    stamp = _num(value)
    if not stamp or stamp <= 0:
        return "—"
    return time.strftime("%H:%M:%S", time.localtime(stamp / 1000))


def field_anchor_ms(row: dict, snapshot_ms: int | None) -> int:
    """农田的计时**锚点**（让 `锚点 + left_time` 等于真实成熟时刻）。

    为什么需要它：`left_time` 是「相对**那次写入**时的剩余量」。而写入有两个来源 ——
    panorama（锚点就是快照时刻）和我们自己的种植回写（锚点其实是**种植那一刻**，
    快照可能已经是几十分钟前的）。用快照时刻去加 `left_time`，就会出现
    「刚种下就显示成熟」（2026-10-17 实测：快照 10:39、11:07 种下小麦 left_time=120000，
    旧算法算出 10:41 成熟，比真实成熟早了 26 分钟，直接把自动收获带偏）。

    可靠锚点 = `plant_time + 配置生长时长 - left_time`：
    `plant_time` 是**绝对**的种植时刻（服务端字段，我们回写时也算成绝对值），
    加生长时长就是成熟时刻，减掉 `left_time` 就还原出「这次写入的锚点」。
    拿不到 `plant_time` / 配置时退回快照时刻（那时的口径本来就是它）。
    """
    left = _num(row.get("left_time"))
    planted = _num(row.get("plant_time"))
    grow = crop_produce_ms(row.get("plant_item_id"))
    if left is not None and planted and planted > 0 and grow:
        return int(planted) + int(grow) - int(left)
    return int(snapshot_ms or 0)


def field_mature_ms(row: dict, snapshot_ms: int | None) -> int | None:
    """地块的**真实成熟时刻**（绝对毫秒）；拿不到 `left_time` 返回 None。"""
    left = _num(row.get("left_time"))
    if left is None:
        return None
    return field_anchor_ms(row, snapshot_ms) + int(left)


def human_ms(value: object) -> str:
    """毫秒 → 人话（负数=已过）。"""
    number = _num(value)
    if number is None:
        return "未知"
    negative = number < 0
    seconds = abs(number) // 1000
    if seconds < 60:
        text = f"{seconds} 秒"
    elif seconds < 3600:
        text = f"{seconds // 60} 分" + (f" {seconds % 60} 秒" if seconds % 60 else "")
    elif seconds < 86400:
        text = f"{seconds // 3600} 时" + (f" {seconds % 3600 // 60} 分" if seconds % 3600 else "")
    else:
        text = f"{seconds // 86400} 天" + (f" {seconds % 86400 // 3600} 时"
                                           if seconds % 86400 else "")
    return f"已过 {text}" if negative else text


# ============================================================================
# 二、到期推算（纯本地）
# ============================================================================

@dataclass
class Due:
    """一件「到点」的事：农田成熟 / 工厂完工 / 动物产出。"""

    kind: str                     # field / factory / animal
    id: int                       # 地块 / 产品 / 动物 的实例 ID
    label: str                    # 人话标签
    due_ms: int                   # 到期时刻（绝对毫秒）
    left_ms: int                  # 距到期（负=已过）
    detail: str = ""              # 补充（坐标 / 产物 / 喂养时间…）
    owner_id: int | None = None   # 工厂产品所属工厂
    ready: bool = False           # 现在已经可以「收」了

    def text(self, now_ms: int | None = None) -> str:
        left = self.left_ms if now_ms is None else self.due_ms - int(now_ms)
        state = "可收" if left <= 0 else f"还有 {human_ms(left)}"
        return f"[{KIND_LABELS.get(self.kind, self.kind)}] {self.label} ｜ {state}"


@dataclass
class Snapshot:
    """当前快照 + 新鲜度（所有相对推算的基准）。"""

    id: int | None = None
    taken_ms: int = 0
    taken_at: str = ""
    origin: str = ""

    def age_ms(self, now_ms: int | None = None) -> int:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        return max(0, now - int(self.taken_ms or now))

    def state(self, now_ms: int | None = None) -> str:
        age = self.age_ms(now_ms)
        if not self.taken_ms:
            return "unknown"
        if age <= FRESH_WARN_MS:
            return "fresh"
        return "warn" if age <= FRESH_STALE_MS else "stale"

    def describe(self, now_ms: int | None = None) -> str:
        if not self.taken_ms:
            return "（库里还没有快照）"
        state = {"fresh": "新鲜", "warn": "偏旧", "stale": "已过期"}[self.state(now_ms)]
        return (f"快照 #{self.id} ｜ 报文时刻 {self.taken_at} ｜ 龄 {human_ms(self.age_ms(now_ms))}"
                f"（{state}）")


def current_snapshot(store) -> Snapshot:
    """取当前快照信息（读库，不发包）。"""
    snap = store.current_snapshot() if store is not None else None
    if not snap:
        return Snapshot()
    return Snapshot(id=snap.get("id"), taken_ms=int(snap.get("taken_ms") or 0),
                    taken_at=str(snap.get("taken_at") or ""),
                    origin=f"db://{snap.get('id')}")


def scan_fields(store, snap: Snapshot, now_ms: int) -> list[Due]:
    """农田：到期 = **真实成熟时刻**（优先 `plant_time + 配置生长`，退回快照时刻 + left_time）。

    `ready` 同时认两种口径：`left_time <= 0`（服务端已说过期）或 `due <= now`
    （按绝对时刻已经到点）—— 后者正是「种下就开倒计时、到点立刻算成熟」的依据。
    """
    out: list[Due] = []
    for row in store.table_rows("farm_field"):
        crop = _num(row.get("plant_item_id"))
        if crop is None or crop <= 0:
            continue                                   # 空地
        left = _num(row.get("left_time"))
        if left is None:
            continue                                   # 空地/缺字段：没有计时可言
        due = field_mature_ms(row, snap.taken_ms)
        if due is None:
            continue
        out.append(Due(kind=KIND_FIELD, id=int(row["id"]),
                       label=f"地块 {row['id']} {label_of(crop)}",
                       due_ms=due, left_ms=due - now_ms,
                       ready=(left <= 0 or due <= now_ms),
                       detail=f"坐标 ({row.get('x')}, {row.get('y')})"
                              f" ｜ 配置生长 {human_ms(crop_produce_ms(crop))}"
                              f" ｜ 种植 {stamp_text(row.get('plant_time'))}"))
    return out


def scan_factories(store, snap: Snapshot, now_ms: int) -> list[Due]:
    """工厂：到期 = **绝对完工时刻**（`factory_lover.product_due_ms`），不是「快照时刻 + left_time」。

    为什么改：`left_time` 是「写入它的那一刻」的剩余量，不会自己走。早该出炉的锅在库里
    永远写着正数，用「快照 + left_time」排就永远不会到点 → 自动收工厂一轮轮空转
    （用户报「自动化完全是无效的状态」）。有 `produce_start_time` 就按
    `start + 配置时长` 算，与快照新旧无关；没有才退回快照时刻 + `left_time`。
    """
    out: list[Due] = []
    factories = {int(f["id"]): f for f in store.table_rows("farm_factory")
                 if f.get("id") is not None}
    import factory_lover as _fl

    # 被 `20009`（还没完工）按住的锅：到点前**不报可收** —— 否则探针说「有锅好了」、
    # 预演却挑不出目标，每 8 秒空转一次（2026-11-19）。
    held = _fl.harvest_hold(store, now_ms=now_ms)
    for row in store.table_rows("farm_factory_product"):
        product = _num(row.get("item_id"))
        if product is None:
            continue
        product_id = _num(row.get("product_id"))
        if product_id is not None and int(product_id) in held:
            continue
        left = _fl.product_left_ms(row, now_ms=now_ms)
        if left is None:
            continue
        due = _fl.product_due_ms(row, base_ms=snap.taken_ms)
        if due is None:
            due = now_ms + left
        factory_id = _num(row.get("factory_id")) or _num(row.get("id"))
        factory = factories.get(int(factory_id or 0)) or {}
        out.append(Due(kind=KIND_FACTORY, id=int(_num(row.get("product_id")) or 0),
                       label=f"{label_of(factory.get('item_id'))} #{factory_id} → "
                             f"{label_of(product)}",
                       due_ms=due, left_ms=due - now_ms,
                       ready=(left <= 0 or due <= now_ms),
                       owner_id=int(factory_id) if factory_id else None,
                       detail=f"开产 {stamp_text(row.get('produce_start_time'))}"))
    return out


def scan_animals(store, snap: Snapshot, now_ms: int) -> list[Due]:
    """养殖：到期 = `last_feed_time + 产物 time_produce×1000`（**绝对时间戳，与快照无关**）。

    `last_feed_time < 0`（TEMP_TIME）= 从没喂过 → 没有计时（空闲可喂，是 `lover_actions` 的事）。
    """
    out: list[Due] = []
    for row in store.table_rows("farm_yard_animal"):
        species = _num(row.get("animal_item_id"))
        last_feed = _num(row.get("last_feed_time"))
        if species is None or last_feed is None or last_feed < 0:
            continue
        produce = animal_produce_ms(species)
        if not produce:
            continue
        due = last_feed + produce
        out.append(Due(kind=KIND_ANIMAL, id=int(_num(row.get("animal_id")) or 0),
                       label=f"栏 {row.get('yard_id')} 动物 {row.get('animal_id')} "
                             f"{label_of(species)}",
                       due_ms=due, left_ms=due - now_ms, ready=due <= now_ms,
                       detail=f"上次喂养 {last_feed} ｜ 产出时长 {human_ms(produce)}"))
    return out


def scan(store, *, now_ms: int | None = None,
         kinds: tuple[str, ...] = KINDS) -> tuple[list[Due], Snapshot]:
    """扫全部「有计时的」对象 → `(到期清单, 快照信息)`；清单按到期时刻升序。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    snap = current_snapshot(store)
    out: list[Due] = []
    if store is None:
        return [], snap
    if KIND_FIELD in kinds:
        out += scan_fields(store, snap, now)
    if KIND_FACTORY in kinds:
        out += scan_factories(store, snap, now)
    if KIND_ANIMAL in kinds:
        out += scan_animals(store, snap, now)
    out.sort(key=lambda item: (item.due_ms, item.kind, item.id))
    return out, snap


def due_now(dues: list[Due], now_ms: int | None = None) -> list[Due]:
    """已经到期的（可收 / 可完工）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    return [item for item in dues if item.due_ms <= now]


def upcoming(dues: list[Due], now_ms: int | None = None,
             within_ms: int | None = None) -> list[Due]:
    """还没到期（可选：只看 `within_ms` 之内的）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    out = [item for item in dues if item.due_ms > now]
    if within_ms is not None:
        out = [item for item in out if item.due_ms - now <= within_ms]
    return out


def next_due(dues: list[Due], now_ms: int | None = None) -> Due | None:
    """下一个到期（不含已到期的；已到期的用 `due_now` 先处理掉）。"""
    rest = upcoming(dues, now_ms)
    return min(rest, key=lambda item: item.due_ms) if rest else None


def summarize(dues: list[Due], snap: Snapshot, *, now_ms: int | None = None) -> dict:
    """给定时器/看板用的一页汇总。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    ready = due_now(dues, now)
    nxt = next_due(dues, now)
    per_kind: dict[str, dict] = {}
    for kind in KINDS:
        items = [item for item in dues if item.kind == kind]
        per_kind[kind] = {
            "total": len(items),
            "ready": len([item for item in items if item.due_ms <= now]),
            "next_ms": min([item.due_ms for item in items if item.due_ms > now], default=None),
        }
    return {
        "now_ms": now,
        "snapshot": asdict(snap),
        "snapshot_age_ms": snap.age_ms(now),
        "snapshot_state": snap.state(now),
        "total": len(dues),
        "ready": len(ready),
        "ready_by_kind": {kind: per_kind[kind]["ready"] for kind in KINDS
                          if per_kind[kind]["total"]},
        "next_due_ms": nxt.due_ms if nxt else None,
        "next_in_ms": (nxt.due_ms - now) if nxt else None,
        "next_label": nxt.label if nxt else "",
        "per_kind": per_kind,
    }


# ============================================================================
# 三、命令行
# ============================================================================

def open_store(db_path: Path, *, no_db: bool = False):
    if no_db:
        return None
    import lover_db

    return lover_db.Store(db_path)


def print_report(dues: list[Due], snap: Snapshot, *, now_ms: int, due_only: bool = False,
                 wait_seconds: float | None = None) -> int:
    now = int(now_ms)
    ready = due_now(dues, now)
    rest = upcoming(dues, now)
    print(snap.describe(now))
    if snap.state(now) == "stale":
        print("  ⚠ 快照已超过 30 分钟：农田/工厂的到期时刻都是「快照时刻 + left_time」推的，"
              "越旧越不准 —— 建议刷新（会自动过节流）。")
    if not dues:
        print("（没有正在计时的对象：农田全空、工厂无在产品、动物都没在产出）")
        return 0
    print(f"共 {len(dues)} 件在计时 ｜ 已到点 {len(ready)} 件 ｜ 未到点 {len(rest)} 件")
    if ready:
        print("\n已到点（该去收）：")
        for item in ready:
            print("  · " + item.text(now) + (f" ｜ {item.detail}" if item.detail else ""))
    if not due_only:
        print("\n计时中（最近的在前）：")
        for item in rest[:20]:
            print("  · " + item.text(now) + (f" ｜ {item.detail}" if item.detail else ""))
        if len(rest) > 20:
            print(f"  … 还有 {len(rest) - 20} 件")
    nxt = next_due(dues, now)
    if nxt:
        in_ms = nxt.due_ms - now
        print(f"\n下一个到期：{nxt.label} ｜ 还有 {human_ms(in_ms)}（{in_ms} ms）")
        if wait_seconds is not None:
            return 0 if in_ms <= int(wait_seconds * 1000) else 3
    elif wait_seconds is not None and ready:
        return 0
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="本地计时：算出「还有多久到期」，不发任何包")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 文件路径")
    parser.add_argument("--no-db", action="store_true", help="不读库（只用于自检/调试）")
    parser.add_argument("--kind", action="append", default=[], choices=list(KINDS),
                        help="只看某类（可重复）：field / factory / animal")
    parser.add_argument("--due-only", action="store_true", help="只列已到点的")
    parser.add_argument("--within", type=float, default=None, metavar="SECONDS",
                        help="只列这么多秒内要到期的（未到点的）")
    parser.add_argument("--wait", type=float, nargs="?", const=DEFAULT_WAIT_SECONDS,
                        default=None, metavar="SECONDS",
                        help="退出码语义化：有到期或 N 秒内有到期 → 0，否则 3（给定时器/脚本用）")
    parser.add_argument("--json", action="store_true", help="输出机器可读的 JSON")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    kinds = tuple(args.kind) or KINDS
    now = int(time.time() * 1000)
    store = open_store(Path(args.db), no_db=args.no_db)
    try:
        dues, snap = scan(store, now_ms=now, kinds=kinds)
        if args.json:
            payload = summarize(dues, snap, now_ms=now)
            payload["entries"] = [
                {"kind": item.kind, "id": item.id, "label": item.label, "due_ms": item.due_ms,
                 "left_ms": item.due_ms - now, "ready": item.due_ms <= now,
                 "owner_id": item.owner_id, "detail": item.detail} for item in dues]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if args.wait is not None:
                nxt = next_due(dues, now)
                if due_now(dues, now):
                    return 0
                return 0 if (nxt and nxt.due_ms - now <= int(args.wait * 1000)) else 3
            return 0
        if args.within is not None:
            within = int(args.within * 1000)
            dues = [item for item in dues if item.due_ms <= now + within]
        code = print_report(dues, snap, now_ms=now, due_only=args.due_only,
                            wait_seconds=args.wait)
        return code
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


# ============================================================================
# 四、离线自检
# ============================================================================

def selftest() -> int:
    """构造一份「三处都在计时」的快照，验证到期推算与边界（不发包、不碰真库）。"""
    import tempfile

    import lover_db

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    now = 1792158465460                     # 固定基准，自检可复现
    snap_ms = now - 120000                  # 快照比现在早 2 分钟

    # --- 配置表：时长必须来自配置，不写死 ---
    check("作物生长时长取自配置表（小麦 120s → 120000ms）",
          crop_produce_ms(201001) == 120000, str(crop_produce_ms(201001)))
    check("甘蔗生长 1800s → 1800000ms", crop_produce_ms(201004) == 1800000,
          str(crop_produce_ms(201004)))
    check("动物产出时长走「物种→产物」链（母鸡 1200s → 1200000ms）",
          animal_produce_ms(104001) == 1200000, str(animal_produce_ms(104001)))
    check("奶牛 3600s → 3600000ms", animal_produce_ms(104002) == 3600000,
          str(animal_produce_ms(104002)))
    check("非物种 ID 查不出时长（不瞎猜）", animal_produce_ms(201001) is None)

    tmp = Path(tempfile.mkdtemp(prefix="lover_tick_selftest_"))
    try:
        doc = {"result": 1, "messages": [
            {"op_time": snap_ms, "msg_type": 2,
             # 农田：① 还有 30s 成熟 ② 已成熟（left_time<0） ③ 生长中但有 10 分钟
             # ⚠ `plant_time` 必须与 `left_time` 自洽：真实报文里恒有
             #   `plant_time + 配置生长 == 报文时刻 + left_time`（同一块地跨多份快照验证过）。
             # 所以这里按这个恒等式**算** plant_time，而不是随手填 snap_ms ——
             # 否则 fixture 自己就自相矛盾，新锚点会算到另一个时刻上去。
             "fields": [
                 {"id": 7001, "x": 1, "y": 1, "plant_item_id": 201001,
                  "plant_time": snap_ms + 30000 - 120000, "left_time": 30000},
                 {"id": 7002, "x": 2, "y": 1, "plant_item_id": 201001,
                  "plant_time": snap_ms - 5000 - 120000, "left_time": -5000},
                 {"id": 7003, "x": 3, "y": 1, "plant_item_id": 201004,
                  "plant_time": snap_ms + 600000 - 1800000, "left_time": 600000},
                 {"id": 7004, "x": 4, "y": 1, "plant_item_id": -1, "plant_time": -1},
                 # ⑤ 我们自己的种植回写：快照是 2 分钟前的，但作物是**刚刚**种下的
                 #    （left_time = 满生长时长）。旧算法会算成「快照+2 分 = 早已成熟」，
                 #    新锚点必须算出「plant_time + 生长」= 未来。
                 {"id": 7005, "x": 5, "y": 1, "plant_item_id": 201001,
                  "plant_time": now + 5000, "left_time": 120000},
             ],
             "factories": [
                 {"id": 8001, "item_id": 105005, "products": [
                     {"product_id": 8101, "item_id": 204014, "left_time": 60000,
                      "produce_start_time": snap_ms + 60000 - 1200000},
                     {"product_id": 8102, "item_id": 204015, "left_time": -1000,
                      "produce_start_time": snap_ms - 1000 - 2400000},
                 ]},
             ],
             "yards": [
                 {"id": 9001, "item_id": 103001, "x": 13, "y": 21, "animals": [
                     # 刚喂过：产出时刻 = last_feed + 1200s → 比 now 晚 10 分钟
                     {"animal_id": 9101, "animal_item_id": 104001, "product_status": 0,
                      "last_feed_time": now - 120000},
                     # 从没喂过：没有计时
                     {"animal_id": 9102, "animal_item_id": 104001, "product_status": 0,
                      "last_feed_time": -1},
                     # 早就该产出了（绝对时间戳，不受快照时刻影响）
                     {"animal_id": 9103, "animal_item_id": 104002, "product_status": 0,
                      "last_feed_time": now - 7200000},
                 ]},
             ]},
        ]}
        store = lover_db.Store(tmp / "tick.sqlite3")
        store.save_snapshot(doc, {"note": "selftest"}, source="selftest", kind="selftest")
        # 快照的 taken_ms 由入库时的本地时钟决定，自检里把它改成固定值以便断言
        store.query("SELECT 1")
        with store._lock, store._conn:                       # noqa: SLF001 —— 自检直接改基准时刻
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (snap_ms,))   # noqa: SLF001

        dues, snap = scan(store, now_ms=now)
        check("扫出 8 件在计时的对象（4 农田 + 2 工厂产品 + 2 动物）", len(dues) == 8,
              str([(d.kind, d.id) for d in dues]))
        check("清单按到期时刻升序",
              [d.due_ms for d in dues] == sorted(d.due_ms for d in dues))
        check("快照信息读到了（基准时刻正确）", snap.taken_ms == snap_ms,
              f"{snap.taken_ms} vs {snap_ms}")

        by_id = {item.id: item for item in dues}
        check("农田：left_time=30s 的地块到期 = 快照时刻 + 30s（不是 now + 30s！）",
              by_id[7001].due_ms == snap_ms + 30000, str(by_id[7001].due_ms))
        check("农田：left_time=-5s 的地块算「已到点」且标可收",
              by_id[7002].ready and by_id[7002].due_ms == snap_ms - 5000,
              str(by_id[7002]))
        check("工厂：left_time=60s 的产品到期 = 快照时刻 + 60s",
              by_id[8101].due_ms == snap_ms + 60000, str(by_id[8101].due_ms))
        check("工厂：完工产品算已到点，且带上所属工厂 ID",
              by_id[8102].ready and by_id[8102].owner_id == 8001, str(by_id[8102]))
        check("养殖：到期 = last_feed_time + 产出时长（**绝对时间戳，不用快照时刻**）",
              by_id[9101].due_ms == (now - 120000) + 1200000, str(by_id[9101].due_ms))
        check("养殖：从没喂过的动物不参与计时（没有到期时刻）", 9102 not in by_id)
        check("养殖：早已过期的奶牛算已到点（与快照新旧无关）", by_id[9103].ready)

        # 工厂那条口径钉：库里 left_time 还写着正数、可墙钟早过了 —— 必须算到点。
        # （2026-10-17 用户报「库存监控自动生产/自动出售无效」的真根因之一）
        stale_due = scan_factories(
            type("S", (), {"table_rows": lambda self, t, *a, **k: (
                [{"id": 8101, "item_id": 105005}] if t == "farm_factory" else
                [{"product_id": 8101, "factory_id": 8101, "item_id": 204014,
                  "left_time": 597697, "produce_start_time": now - 3_000_000}])
                if t == "farm_factory_product" else []})(),
            Snapshot(id=1, taken_ms=snap_ms), now)
        check("工厂：left_time 还是正数、墙钟早过 → 算已到点（不再永远在产）",
              len(stale_due) == 1 and stale_due[0].ready
              and stale_due[0].due_ms == now - 3_000_000 + 1_200_000,
              str(stale_due[:1]))

        # 有了 `plant_time` 这个绝对锚点，**快照多旧都不影响到期时刻**（这正是本次修的 bug）
        older = Snapshot(id=1, taken_ms=snap_ms - 600000)
        older_field = next(item for item in scan_fields(store, older, now) if item.id == 7001)
        check("快照越旧 → 有 plant_time 的地块到期时刻**不变**（锚点是种植时刻）",
              older_field.due_ms == by_id[7001].due_ms, str(older_field.due_ms))
        check("锚点公式：plant_time + 配置生长 - left_time",
              field_anchor_ms({"plant_item_id": 201001, "plant_time": 5000,
                               "left_time": 30000}, 1) == 5000 + 120000 - 30000,
              str(field_anchor_ms({"plant_item_id": 201001, "plant_time": 5000,
                                   "left_time": 30000}, 1)))
        check("没有 plant_time 的地块退回快照时刻（老口径，不能算错）",
              field_anchor_ms({"plant_item_id": 201001, "left_time": 30000}, 777) == 777)
        check("真实成熟时刻 = 锚点 + left_time（这块地 11:07 种下、生长 2 分 → 11:09 成熟）",
              field_mature_ms({"plant_item_id": 201001,
                               "plant_time": 1792206442668, "left_time": 120000}, 0)
              == 1792206442668 + 120000,
              str(field_mature_ms({"plant_item_id": 201001,
                                   "plant_time": 1792206442668, "left_time": 120000}, 0)))
        animal_check = next(item for item in scan_animals(store, older, now) if item.id == 9101)
        check("动物到期时刻**不随快照时刻变化**（用的是绝对时间戳）",
              animal_check.due_ms == by_id[9101].due_ms)

        ready = due_now(dues, now)
        check("已到点 5 件（快照龄 2 分钟，30s/60s 的那些早已到点）", len(ready) == 5,
              str([(d.kind, d.id) for d in ready]))
        nxt = next_due(dues, now)
        check("下一个到期 = 7005（刚种下的小麦，2 分后成熟；而不是早已到点的那些）",
              nxt is not None and nxt.id == 7005, str(nxt.id if nxt else None))
        check("未到点清单不含已到点的", all(item.due_ms > now for item in upcoming(dues, now)))
        check("within 过滤只留窗口内的",
              all(item.due_ms - now <= 65000 for item in upcoming(dues, now, within_ms=65000)))

        summary = summarize(dues, snap, now_ms=now)
        check("汇总：总数/已到点/分类计数一致",
              summary["total"] == 8 and summary["ready"] == 5
              and summary["ready_by_kind"] == {"field": 2, "factory": 2, "animal": 1},
              str(summary["ready_by_kind"]))
        check("汇总：带上下一个到期与快照新鲜度",
              summary["next_in_ms"] is not None and summary["snapshot_state"] == "fresh",
              str(summary["snapshot_state"]))

        # --- 新鲜度 ---
        fresh = Snapshot(id=1, taken_ms=now - 60000)
        warn = Snapshot(id=1, taken_ms=now - 20 * 60 * 1000)
        stale = Snapshot(id=1, taken_ms=now - 40 * 60 * 1000)
        check("新鲜度三档：1 分钟=fresh / 20 分钟=warn / 40 分钟=stale",
              (fresh.state(now), warn.state(now), stale.state(now)) == ("fresh", "warn", "stale"),
              f"{fresh.state(now)}/{warn.state(now)}/{stale.state(now)}")
        check("没有快照时状态是 unknown（不假装新鲜）",
              Snapshot().state(now) == "unknown")
        check("龄的计算不会为负", Snapshot(id=1, taken_ms=now + 5000).age_ms(now) == 0)

        # --- 只扫指定类别 ---
        only_animals, _ = scan(store, now_ms=now, kinds=(KIND_ANIMAL,))
        check("--kind 过滤只扫指定类别（养殖 2 只在产出）",
              len(only_animals) == 2 and all(item.kind == KIND_ANIMAL for item in only_animals),
              str([(d.kind, d.id) for d in only_animals]))
        check("空库不炸（没有快照时返回空清单）",
              scan(lover_db.Store(tmp / "empty.sqlite3"), now_ms=now)[0] == [])

        # --- 人话输出 ---
        check("human_ms：负数说「已过」、>1 时说「时 分」",
              human_ms(-5000).startswith("已过") and "时" in human_ms(7200000),
              f"{human_ms(-5000)} / {human_ms(7200000)}")
        check("Due.text 会说「可收」或还剩多久",
              "可收" in by_id[7002].text(now) and "还有" in by_id[7003].text(now),
              f"{by_id[7002].text(now)} ｜ {by_id[7003].text(now)}")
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

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 配置源 {catalog.DEFAULT_CATALOG.name}")
    for failure in failures:
        print(f"  ✗ {failure}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
