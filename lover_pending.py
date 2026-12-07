#!/usr/bin/env python3
"""写请求的「先登记、后对账」台账 —— 超时之后到底生效没，看数据，不猜。

为什么要它
----------
这类游戏的写接口 body 里**没有客户端幂等键**（固定 `beehive_id + item_id + token +
fv + ts + sig`），服务端认不出「这是同一次重发」。所以网络超时时两头都不能走：

* 不能自动重试 —— 可能已经生效，重试就是双收/双花；
* 也不能当没发生 —— 可能确实没生效，下一轮判据又会发一次（变成隐式重试）。

唯一站得住的办法是**看数据**：发包前把这一行的关键字段记下来（写前指纹），
超时就挂 `pending`；下一次拿到**比这次写更新**的快照时比对：
变了 = 已经生效（`landed`），没变且过了宽限期 = 没生效（`lost`，可以安全重发）。

落在哪
------
复用 `lover_db` 里早就有的 `mutation` 表（`status` / `before_json` 就是干这个的），
**不新建表**。状态取值：

    pending  已发出、还不知道结果（要等新快照对账）
    landed  新快照显示这一行变了（或行已不在）→ 这次写生效了
    lost    新快照比写请求新，但那一行没变 → 没生效，可安全重发
    aborted 一条都没发（本地拦下 / 新鲜度闸挡住）→ 不需要对账

纪律
----
* **绝不自动重发** —— 本模块只给结论（`lost`），发不发由动作层决定；
* 判「生效/没生效」必须用**比这次写更新**的快照，否则数据本身就是旧的，
  拿它判等于自己骗自己（`SETTLE_MIN_MS` 就是这道保险）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

#: 写前指纹看哪些字段（按表）。加一张表 = 加一行。
WATCH_FIELDS: dict[str, tuple[str, ...]] = {
    "farm_terrain": ("collect_count", "revive_count", "revive_status"),
    "farm_field": ("plant_item_id", "left_time", "product_status"),
    # 工厂产物：主键是 product_id，不要拿它当「变化字段」比（永远相等）。
    # 收完工 = 这一行从表里消失 → reconcile 会把「行没了」判成 landed。
    "farm_factory_product": ("item_id", "left_time"),
    "farm_yard_animal": ("product_status", "left_time"),
}

#: 快照至少要比写请求晚这么多，才有资格判「生效没生效」
SETTLE_MIN_MS = 5_000
#: 写请求过了这么久还没被新快照推翻 → 判 `lost`
DEFAULT_GRACE_MS = 90_000


# ============================================================================
# 一、写前登记：动作 → 「这张表的这一行」
# ============================================================================

#: 动作 id → `(ctx, preview) -> [{"table", "key", "watch", "before", "label"}]`
WATCHERS: dict[str, object] = {}


def watcher(*action_ids: str):
    """把「这个动作动的是哪张表的哪一行」登记进来（没登记的动作不会被记账）。"""
    def decorate(func):
        for action_id in action_ids:
            WATCHERS[str(action_id)] = func
        return func
    return decorate


def row_of(store, table: str, key: dict) -> dict | None:
    """当前快照里的那一行（读不到给 None）。"""
    if store is None or table not in WATCH_FIELDS:
        return None
    try:
        rows = store.table_rows(table, where=dict(key))
    except Exception:  # noqa: BLE001 —— 读库失败不能影响发包
        return None
    return rows[0] if rows else None


def fingerprint(store, table: str, key: dict,
                watch: tuple[str, ...] | None = None) -> dict | None:
    """写前指纹：只记「判据依赖的那几个字段」，不存整行（省空间、diff 也好读）。"""
    row = row_of(store, table, key)
    if row is None:
        return None
    fields = watch or WATCH_FIELDS.get(table, ())
    return {field: row.get(field) for field in fields}


def _terrain_items(ctx, kind: str, ids) -> list[dict]:
    out: list[dict] = []
    for raw_id in ids:
        try:
            key = {"kind": str(kind), "id": int(raw_id)}
        except (TypeError, ValueError):
            continue
        before = fingerprint(ctx.store, "farm_terrain", key)
        if before is None:
            continue          # 库里没有这一行 → 记不了指纹，干脆不记
        out.append({"table": "farm_terrain", "key": key, "before": before,
                    "watch": list(WATCH_FIELDS["farm_terrain"]),
                    "label": f"{kind}#{key['id']}"})
    return out


#: 一个动作最多登记多少行 —— 收全部几十块地时不至于把台账灌爆
MAX_ITEMS_PER_ACTION = 80


def _rows_of(targets) -> list[dict]:
    """从 `preview.targets` 里抠出「要动的那些行」。

    收获的 `Target` 和种植的 `Plan` 都有 `.rows`（地块行），所以一个函数吃两种；
    传进来的也可能直接是行列表。
    """
    rows: list[dict] = []
    if isinstance(targets, list):
        for item in targets:
            if isinstance(item, dict):
                rows.append(item)
                continue
            for row in getattr(item, "rows", []) or []:
                if isinstance(row, dict):
                    rows.append(row)
    for row in rows[:MAX_ITEMS_PER_ACTION]:
        yield row


def _items_of(ctx, table: str, keys: list[dict], *, label: str) -> list[dict]:
    """`[(主键)]` → 写台账条目（库里没有这一行就跳过，记不了指纹）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for key in keys[:MAX_ITEMS_PER_ACTION]:
        token = "|".join(str(v) for v in key.values())
        if token in seen:
            continue
        seen.add(token)
        before = fingerprint(ctx.store, table, key)
        if before is None:
            continue
        out.append({"table": table, "key": key, "before": before,
                    "watch": list(WATCH_FIELDS.get(table, ())),
                    "label": f"{label}{token}"})
    return out


def _id_keys(rows, column: str = "id") -> list[dict]:
    keys: list[dict] = []
    for row in rows:
        try:
            keys.append({column: int(row.get(column))})
        except (TypeError, ValueError):
            continue
    return keys


@watcher("harvest.item", "harvest.ripe", "harvest.all")
def _watch_harvest(ctx, preview) -> list[dict]:
    """农田收获：每块地一行 —— 收完 `plant_item_id`/`left_time` 必变。"""
    keys = _id_keys(_rows_of(preview.targets))
    return _items_of(ctx, "farm_field", keys, label="field#")


@watcher("plant.item", "plant.all")
def _watch_plant(ctx, preview) -> list[dict]:
    """种植：同样按地块行记（种完 `plant_item_id` 从 -1 变成作物）。"""
    keys = _id_keys(_rows_of(preview.targets))
    return _items_of(ctx, "farm_field", keys, label="field#")


@watcher("factory.harvest")
def _watch_factory(ctx, preview) -> list[dict]:
    """工厂收完工：按**产物行**记（收走 = 那一行从表里消失 → landed）。"""
    keys: list[dict] = []
    for target in preview.targets or []:
        for product in getattr(target, "ready", []) or []:
            if not isinstance(product, dict):
                continue
            try:
                keys.append({"product_id": int(product.get("product_id"))})
            except (TypeError, ValueError):
                continue
    return _items_of(ctx, "farm_factory_product", keys, label="product#")


@watcher("animal.auto")
def _watch_animal(ctx, preview) -> list[dict]:
    """养殖一轮（收产物 + 喂）：按**动物行**记 —— 收/喂都会改 `product_status`/`left_time`。"""
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    rows: list[dict] = []
    for group in (plan.get("animal_harvest") or []) + (plan.get("feeds") or []):
        for row in getattr(group, "animals_rows", []) or []:
            if isinstance(row, dict):
                rows.append(row)
    keys = _id_keys(rows, "animal_id")
    return _items_of(ctx, "farm_yard_animal", keys, label="animal#")


@watcher("farm.hive.harvest")
def _watch_hive(ctx, preview) -> list[dict]:
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "hive":
        return []
    return _terrain_items(ctx, "beehives", [plan.get("id")])


@watcher("farm.hive.harvest_all", "farm.hive.auto")
def _watch_hive_all(ctx, preview) -> list[dict]:
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "hive_all":
        return []
    return _terrain_items(ctx, "beehives", plan.get("ids") or [])


@watcher("farm.orchard.harvest")
def _watch_orchard(ctx, preview) -> list[dict]:
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "orchard":
        return []
    return _terrain_items(ctx, str(plan.get("kind") or ""), [plan.get("id")])


@watcher("farm.orchard.harvest_all")
def _watch_orchard_all(ctx, preview) -> list[dict]:
    plan = preview.targets if isinstance(preview.targets, dict) else {}
    if plan.get("mode") != "orchard_all":
        return []
    return _terrain_items(ctx, "fruit_trees", plan.get("ids") or [])


def begin(ctx, preview) -> list[int]:
    """发包**之前**登记意图 → 返回 mutation id 列表（动作没登记就返回空）。"""
    action_id = str((preview.action or {}).get("id") or "")
    func = WATCHERS.get(action_id)
    store = getattr(ctx, "store", None)
    if func is None or store is None:
        return []
    try:
        items = func(ctx, preview) or []
    except Exception:  # noqa: BLE001 —— 记账失败不能挡住发包
        return []
    ids: list[int] = []
    for item in items:
        try:
            ids.append(store.record_mutation(
                item["table"], item["key"], "write", before=item["before"], after={},
                status="pending", endpoint=action_id,
                note=f"{action_id}｜{item.get('label') or ''}｜等新快照对账"))
        except Exception:  # noqa: BLE001
            continue
    return ids


def settle(store, ids, outcome) -> None:
    """发包之后先做一个**粗结论**：一条没发 → aborted；确定成功 → landed；其余留 pending 等对账。"""
    if store is None or not ids:
        return
    if getattr(outcome, "aborted", False) or not getattr(outcome, "sent", 0):
        status, note = "aborted", "一条都没发（本地拦下或新鲜度闸挡住）"
    elif getattr(outcome, "ok", False):
        status, note = "landed", "服务端 result=1 已受理"
    else:
        status, note = None, "已发出但结果不确定 —— 等新快照对账"
    for mutation_id in ids:
        try:
            if status is None:
                store.mark_mutation(mutation_id, "pending", note=note)
            else:
                store.mark_mutation(mutation_id, status, note=note)
        except Exception:  # noqa: BLE001
            continue


# ============================================================================
# 二、对账（拿比这次写更新的快照来判）
# ============================================================================

def _key_of(table: str, row_key: object) -> dict | None:
    """`mutation.row_key`（`beehives|9236366803`）→ 主键字典。"""
    import lover_db

    spec = lover_db.TABLE_SPECS.get(table)
    if not spec:
        return None
    parts = str(row_key or "").split("|")
    cols = list(spec["key"])
    if len(parts) != len(cols):
        return None
    out: dict = {}
    for col, raw in zip(cols, parts):
        text = str(raw).strip()
        try:
            out[col] = int(text) if text.lstrip("-").isdigit() else text
        except (TypeError, ValueError):
            out[col] = text
    return out


def _ts_ms(text: object) -> int:
    try:
        return int(time.mktime(time.strptime(str(text), "%Y-%m-%d %H:%M:%S")) * 1000)
    except (TypeError, ValueError, OverflowError):
        return 0


def _norm(value: object) -> str:
    """比较用的规范值（`50` 与 `"50"` 算一样，`None` 与空串算一样）。"""
    if value is None or value == "":
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def reconcile(store, *, grace_ms: int = DEFAULT_GRACE_MS, limit: int = 200,
              now_ms: int | None = None) -> dict:
    """逐条 pending 对账 → `{"checked", "landed", "lost", "waiting", "items"}`。

    「数据比这次写新」是硬条件：快照不比写请求晚，就没资格判（记为 waiting）。
    """
    out = {"checked": 0, "landed": 0, "lost": 0, "waiting": 0, "items": []}
    if store is None:
        return out
    try:
        rows = store.mutations(status="pending", limit=limit)
    except Exception:  # noqa: BLE001
        return out
    snap = store.current_snapshot() or {}
    snap_ms = int(snap.get("taken_ms") or 0)
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    for record in rows:
        out["checked"] += 1
        table = str(record.get("table_name") or "")
        key = _key_of(table, record.get("row_key"))
        written_ms = _ts_ms(record.get("ts"))
        if key is None or snap_ms <= written_ms + SETTLE_MIN_MS:
            out["waiting"] += 1
            continue
        current = row_of(store, table, key)
        before = dict(record.get("before") or {})
        if current is None:      # 行没了（被砍/被收干净）→ 也算生效
            store.mark_mutation(record["id"], "landed", note="这一行已不在（服务端那边没了）")
            out["landed"] += 1
            out["items"].append({"id": record["id"], "table": table,
                                 "row_key": record.get("row_key"), "status": "landed",
                                 "change": "行已消失"})
            continue
        changed = {field: (before.get(field), current.get(field))
                   for field in before
                   if _norm(before.get(field)) != _norm(current.get(field))}
        if changed:
            detail = "、".join(f"{field} {_norm(old)}→{_norm(new)}"
                              for field, (old, new) in changed.items())
            store.mark_mutation(record["id"], "landed", note="服务端已变：" + detail)
            out["landed"] += 1
            out["items"].append({"id": record["id"], "table": table,
                                 "row_key": record.get("row_key"), "status": "landed",
                                 "change": detail})
        elif now - written_ms > int(grace_ms):
            store.mark_mutation(record["id"], "lost",
                                note="新快照里这一行没变 —— 这次写没生效，可以安全重发")
            out["lost"] += 1
            out["items"].append({"id": record["id"], "table": table,
                                 "row_key": record.get("row_key"), "status": "lost",
                                 "change": "没变"})
        else:
            out["waiting"] += 1
    return out


#: 台账保留天数（超期的 `landed`/`aborted` 顺手清掉）
#: ⚠ 2026-11-27 由 30 天收紧到 3 天：`landed` 是「这条请求服务端受理了」的审计回执，
#: 一次数据刷新就会写十几条，30 天能堆到 2.4 万行 / 十几 MB，而回查只需要最近几天。
PURGE_KEEP_DAYS = 3
#: `applied`（历史写流水）**另算**：它是纯审计，量却最大 ——
#: 2026-11-19 实测两号各 7.1 万 / 8.0 万行，占满整张表，`pending` 面板与对账查询
#: 都得绕着一大堆死行扫。留 3 天足够回溯「这两天到底落了几笔」。
APPLIED_KEEP_DAYS = 3
#: 清理间隔：别每次入库都 DELETE 一趟
PURGE_EVERY_MS = 6 * 3600_000


def maybe_purge(store, *, now_ms: int | None = None) -> int:
    """最多每 6 小时清一次过期台账 → 删了几行（失败当 0）。"""
    if store is None:
        return 0
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    try:
        last = int(store.get_meta("pending.purged_ms") or 0)
        if now - last < PURGE_EVERY_MS:
            return 0
        removed = int(store.purge_mutations(keep_days=PURGE_KEEP_DAYS))
        removed += int(store.purge_mutations(keep_days=APPLIED_KEEP_DAYS,
                                             statuses=("applied",)))
        store.set_meta("pending.purged_ms", str(now))
        return removed
    except Exception:  # noqa: BLE001
        return 0


def reconcile_quietly(store) -> dict:
    """给「快照入库」这类地方用的包装：**永不抛**（对账失败不能影响入库）。"""
    try:
        result = reconcile(store)
    except Exception:  # noqa: BLE001
        return {"checked": 0, "landed": 0, "lost": 0, "waiting": 0, "items": []}
    maybe_purge(store)
    return result


# ============================================================================
# 三、给界面/CLI 看的两个视图
# ============================================================================

def counts(store) -> dict:
    """`{"pending", "landed", "lost", "aborted"}` —— 面板角标用。"""
    out = {key: 0 for key in ("pending", "landed", "lost", "aborted")}
    if store is None:
        return out
    for status in list(out):
        try:
            out[status] = len(store.mutations(status=status, limit=500))
        except Exception:  # noqa: BLE001
            continue
    return out


#: 面板只关心的状态：**悬着没对账的** 和 **判成没生效的**。
#: `applied` / `landed` / `aborted` 是历史，堆上来只会淹掉要看的两类。
PANEL_STATUSES = ("pending", "lost")


def panel_rows(store, *, limit: int = 15) -> list[list[str]]:
    """「写台账」表格行：时间 / 动作 / 目标 / 写前指纹 / 状态 / 说明。

    只列 `pending`（待对账）与 `lost`（没生效）—— 受理成功的写会变成 `applied`，
    留在库里当流水，不必占面板。
    """
    if store is None:
        return []
    rows: list[dict] = []
    for status in PANEL_STATUSES:
        try:
            rows += store.mutations(status=status, limit=limit)
        except Exception:  # noqa: BLE001
            continue
    rows.sort(key=lambda one: (str(one.get("ts") or ""), int(one.get("id") or 0)),
              reverse=True)
    out: list[list[str]] = []
    for record in rows[:limit]:
        before = record.get("before") or {}
        out.append([
            str(record.get("ts") or ""),
            str(record.get("endpoint") or ""),
            str(record.get("row_key") or ""),
            "、".join(f"{k}={_norm(v)}" for k, v in before.items()) or "—",
            str(record.get("status") or ""),
            str(record.get("note") or ""),
        ])
    return out


def summary(store) -> str:
    """一句人话：现在有几条悬着、几条判成没生效。"""
    data = counts(store)
    if not any(data.values()):
        return "写台账：干净（没有悬着没对账的写请求）"
    bits = [f"待对账 {data['pending']}"]
    if data["lost"]:
        bits.append(f"**没生效 {data['lost']}**")
    if data["landed"]:
        bits.append(f"已生效 {data['landed']}")
    return "写台账：" + " ｜ ".join(bits)


# ============================================================================
# 自检（用假 Store：不建库、不联网）
# ============================================================================

class _FakeStore:
    """只实现 reconcile 用到的那几个方法。"""

    def __init__(self, rows: dict, snap_ms: int):
        self._rows = rows                      # {(table, row_key): row}
        self._snap_ms = snap_ms
        self.mutations_log = [
            {"id": 1, "ts": "2026-10-29 10:00:00", "table_name": "farm_terrain",
             "row_key": "beehives|1", "status": "pending",
             "before": {"collect_count": 100}, "after": {}, "endpoint": "farm.hive.harvest"},
            {"id": 2, "ts": "2026-10-29 10:00:00", "table_name": "farm_terrain",
             "row_key": "beehives|2", "status": "pending",
             "before": {"collect_count": 100}, "after": {}, "endpoint": "farm.hive.harvest"},
            {"id": 3, "ts": "2026-10-29 10:00:00", "table_name": "farm_terrain",
             "row_key": "beehives|3", "status": "pending",
             "before": {"collect_count": 100}, "after": {}, "endpoint": "farm.hive.harvest"},
        ]
        self.marked: list[tuple[int, str, str]] = []

    def current_snapshot(self):
        return {"taken_ms": self._snap_ms}

    def mutations(self, status: str | None = None, limit: int = 100):
        rows = [dict(r) for r in self.mutations_log if status is None or r["status"] == status]
        return rows[:limit]

    def table_rows(self, table, snapshot_id=None, *, where=None, limit=None, internal=False):
        key = "|".join(str(where[col]) for col in
                       (("kind", "id") if "kind" in (where or {}) else ("id",))) \
            if where else ""
        row = self._rows.get((table, key))
        return [dict(row)] if row else []

    def mark_mutation(self, mutation_id, status, note=None):
        self.marked.append((int(mutation_id), status, note or ""))
        for record in self.mutations_log:
            if record["id"] == int(mutation_id):
                record["status"] = status


def selftest() -> int:
    import lover_db

    checks: list[tuple[str, bool, str]] = []

    def check_one(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    check_one("动作 → 表/行 的登记表覆盖六类写动作",
              {"farm.hive.harvest", "farm.hive.harvest_all", "farm.hive.auto",
               "farm.orchard.harvest", "farm.orchard.harvest_all",
               "harvest.item", "harvest.ripe", "plant.item", "plant.all",
               "factory.harvest", "animal.auto"} <= set(WATCHERS),
              str(sorted(WATCHERS)))
    check_one("每张登记的表都有「写前指纹看哪些字段」",
              all(table in WATCH_FIELDS for table in
                  ("farm_terrain", "farm_field", "farm_factory_product", "farm_yard_animal")),
              str(sorted(WATCH_FIELDS)))
    check_one("row_key 能解析回主键（beehives|1 → kind+id）",
              _key_of("farm_terrain", "beehives|1") == {"kind": "beehives", "id": 1},
              str(_key_of("farm_terrain", "beehives|1")))

    now = _ts_ms("2026-10-29 10:02:00")       # 比写请求晚 2 分钟（超过 0 秒宽限）
    # 写请求在 10:00:00，快照是 10:00:10（够新）；#1 变了、#2 没变、#3 行没了
    snap_ms = _ts_ms("2026-10-29 10:00:10")
    fake = _FakeStore({
        ("farm_terrain", "beehives|1"): {"kind": "beehives", "id": 1, "collect_count": 0},
        ("farm_terrain", "beehives|2"): {"kind": "beehives", "id": 2, "collect_count": 100},
    }, snap_ms)
    result = reconcile(fake, grace_ms=0, now_ms=now)
    statuses = {item["id"]: item["status"] for item in result["items"]}
    check_one("对账：值变了 → landed（这次写生效了）", statuses.get(1) == "landed", str(statuses))
    check_one("对账：没变 → lost（可以安全重发）", statuses.get(2) == "lost", str(statuses))
    check_one("对账：行没了 → 也算 landed", statuses.get(3) == "landed", str(statuses))
    check_one("对账结果真的写回了台账（mark_mutation 被调用）",
              {1: "landed", 2: "lost", 3: "landed"} == {i: s for i, s, _n in fake.marked},
              str(fake.marked))

    # 快照不比写请求新 → 没资格判，全部 waiting
    stale = _FakeStore({"farm_terrain": None}, _ts_ms("2026-10-29 09:59:50"))
    result = reconcile(stale, grace_ms=0, now_ms=now)
    check_one("快照比写请求旧 → 一律 waiting（不拿旧数据判对错）",
              result["waiting"] == 3 and not stale.marked,
              f"{result} / {stale.marked}")

    # 宽限期内没变的还不能判 lost
    grace = _FakeStore({
        ("farm_terrain", "beehives|1"): {"kind": "beehives", "id": 1, "collect_count": 0},
        ("farm_terrain", "beehives|2"): {"kind": "beehives", "id": 2, "collect_count": 100},
    }, snap_ms)
    result = reconcile(grace, grace_ms=10 * 60_000,
                       now_ms=_ts_ms("2026-10-29 10:00:20"))
    check_one("宽限期没过 → 没变的先记 waiting，不急着判 lost",
              result["lost"] == 0 and result["waiting"] >= 1, str(result))

    # ---- begin()：用一个假 Store 真跑一遍，确认登记到「正确的表 + 主键 + 指纹字段」----
    from types import SimpleNamespace

    class _LedgerStore:
        def __init__(self, rows):
            self._rows = {key: row for key, row in rows.items()}
            self.recorded: list[dict] = []

        def table_rows(self, table, snapshot_id=None, *, where=None, limit=None,
                       internal=False):
            token = (table, "|".join(str(v) for v in (where or {}).values()))
            row = self._rows.get(token)
            return [dict(row)] if row else []

        def record_mutation(self, table, key, op, before=None, after=None, *,
                            snapshot_id=None, endpoint="", status="pending", note=""):
            self.recorded.append({"table": table, "key": dict(key),
                                  "before": dict(before or {}), "endpoint": endpoint,
                                  "status": status, "note": note})
            return len(self.recorded)

    def _begin(action_id, targets, rows):
        store = _LedgerStore(rows)
        ids = begin(SimpleNamespace(store=store),
                    SimpleNamespace(action={"id": action_id}, targets=targets))
        return store, ids

    _target = SimpleNamespace(rows=[{"id": 9194835790}])
    _store, _ids = _begin("harvest.ripe", [_target],
                          {("farm_field", "9194835790"): {
                              "id": 9194835790, "plant_item_id": 201006,
                              "left_time": -4973474, "product_status": 0}})
    check_one("农田收获：按**地块行**登记，指纹只留判据字段（不是整行）",
              len(_ids) == 1 and _store.recorded[0]["table"] == "farm_field"
              and set(_store.recorded[0]["before"]) == {"plant_item_id", "left_time",
                                                        "product_status"},
              str(_store.recorded[:1]))

    _store, _ids = _begin("plant.all", [SimpleNamespace(rows=[{"id": 9194835791}])],
                          {("farm_field", "9194835791"): {
                              "id": 9194835791, "plant_item_id": -1,
                              "left_time": None, "product_status": 0}})
    check_one("种植：同一张表、同一条地块（种完 plant_item_id 必变）",
              len(_ids) == 1 and _store.recorded[0]["before"].get("plant_item_id") == -1,
              str(_store.recorded[:1]))

    _store, _ids = _begin("factory.harvest",
                          [SimpleNamespace(ready=[{"product_id": 15825504451}])],
                          {("farm_factory_product", "15825504451"): {
                              "product_id": 15825504451, "item_id": 204002,
                              "left_time": -1}})
    check_one("工厂收完工：按**产物行**登记（收走 = 那一行消失 → landed）",
              len(_ids) == 1 and _store.recorded[0]["table"] == "farm_factory_product",
              str(_store.recorded[:1]))

    _store, _ids = _begin("animal.auto",
                          {"animal_harvest": [SimpleNamespace(
                              animals_rows=[{"animal_id": 77001}])], "feeds": []},
                          {("farm_yard_animal", "77001"): {
                              "animal_id": 77001, "product_status": 2, "left_time": 0}})
    check_one("养殖一轮：按**动物行**登记（收/喂都会改 product_status/left_time）",
              len(_ids) == 1 and _store.recorded[0]["table"] == "farm_yard_animal",
              str(_store.recorded[:1]))

    _store, _ids = _begin("warehouse.sell", [{"id": 1}], {})
    check_one("没登记的动作一条都不记（不会瞎猜它动了哪张表）",
              _ids == [] and not _store.recorded, str(_ids))

    check_one("settle：一条都没发 → aborted（不需要对账）",
              _settle_status(aborted=True, sent=0, ok=False) == "aborted", "")
    check_one("settle：受理 → landed", _settle_status(sent=1, ok=True) == "landed", "")
    check_one("settle：发了但没成功 → 留在 pending 等对账",
              _settle_status(sent=1, ok=False) is None, "")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"lover_pending 自检：{passed}/{len(checks)} 项通过 ｜ 表 "
          f"{len(lover_db.TABLE_SPECS)} 张")
    return 0 if passed == len(checks) else 1


class _FakeOutcome:
    def __init__(self, *, sent: int = 0, ok: bool = False, aborted: bool = False):
        self.sent, self.ok, self.aborted = int(sent), bool(ok), bool(aborted)


def _settle_status(**kwargs):
    """跑一遍 settle，返回它给台账定的状态（None = 留在 pending）。"""
    store = _FakeStore({}, 0)
    store.mutations_log = [{"id": 7, "ts": "", "table_name": "farm_terrain",
                            "row_key": "beehives|1", "status": "pending",
                            "before": {}, "after": {}}]
    settle(store, [7], _FakeOutcome(**kwargs))
    return None if not store.marked else (None if store.marked[0][1] == "pending"
                                          else store.marked[0][1])


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(description="写台账：登记 / 对账 / 查看")
    parser.add_argument("--list", action="store_true", help="看最近的写台账")
    parser.add_argument("--reconcile", action="store_true", help="拿当前快照对账一次（不发包）")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        return selftest()

    import lover_db
    import paths

    store = lover_db.Store(paths.DB_PATH)
    try:
        if args.reconcile:
            result = reconcile(store)
            print(f"对账：检查 {result['checked']} 条 → 生效 {result['landed']} / "
                  f"没生效 {result['lost']} / 待定 {result['waiting']}")
            for item in result["items"]:
                print(f"  #{item['id']} {item['row_key']} → {item['status']}（{item['change']}）")
            return 0
        print(summary(store))
        for row in panel_rows(store, limit=30):
            print("  " + " ｜ ".join(row))
        print(json.dumps(counts(store), ensure_ascii=False))
        return 0
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
