#!/usr/bin/env python3
"""数据偏差台账 —— 记录「我们依据的本地值」和「服务端真实值」对不上的每一次。

为什么值得单独记
----------------
2026-10-29 蜂箱那件事的教训不是「少写一个 if」，而是：**判据可能对、数据可能错**。
那天本地快照说箱里 100 蜜，真实 50，按 100 去收 → `20046 蜂蜜还不能收获`。
这种偏差平时完全看不见：页面显示 100，人也不会怀疑；只有被服务端打回来才暴露一次。

所以把每一次「本地值 vs 服务端值」的不一致**当场记下来**，按动作聚合成一页：

    时间                 动作                  目标              本地      服务端   码
    2026-10-29 16:26     farm.hive.harvest     beehives|9236…    100       50       20046

它有三个用处：
1. **暴露猜错的判据**（同一个动作反复出现偏差 = 判据前提错了）；
2. 给「新鲜度阈值」定数（偏差集中发生在 N 分钟前的数据上 → 阈值就该设成 N）；
3. 排查「页面说能收、点了却说不行」时，先看这一页。

落库
----
仍用 `mutation` 表（`status='drift'`，`before`=本地值、`after`=服务端值），不建新表。
「已看过」用 `drift_seen` 标记，不再计入未处理数。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

STATUS_OPEN = "drift"
STATUS_SEEN = "drift_seen"

#: 同一目标 + 同一动作，去重窗口（这段时间内不重复记，免得起因一样却刷满一屏）
DEDUPE_MS = 10 * 60_000


def record(store, *, action: str, table: str = "", key: dict | None = None,
           field: str = "", local: object = None, server: object = None,
           code: object = "", note: str = "") -> int:
    """记一条偏差 → mutation id（拿不到库就返回 0，**永不影响发包**）。"""
    if store is None:
        return 0
    try:
        if _recent_same(store, action=action, table=table, key=key, field=field,
                        local=local, server=server):
            return 0
        tail = f"code={code}" if code not in (None, "") else ""
        text = "｜".join(bit for bit in (tail, str(note or "").strip()) if bit)
        return int(store.record_mutation(
            table or "unknown", dict(key or {}), str(action),
            before={field or "value": local}, after={field or "value": server},
            endpoint=str(action), status=STATUS_OPEN,
            note=text or "本地值与服务端不一致"))
    except Exception:  # noqa: BLE001 —— 记账失败不能影响业务
        return 0


def _recent_same(store, *, action: str, table: str, key: dict | None, field: str,
                 local: object, server: object) -> bool:
    """十分钟内同样的偏差已经记过 → 不重复记。"""
    import time

    try:
        rows = store.mutations(status=STATUS_OPEN, limit=50)
    except Exception:  # noqa: BLE001
        return False
    import lover_db

    want_key = lover_db.row_key_of(table, key) if (table in lover_db.TABLE_SPECS and key) \
        else "|".join(f"{k}={v}" for k, v in (key or {}).items())
    now = time.time() * 1000
    for row in rows:
        if str(row.get("endpoint") or "") != action or str(row.get("row_key") or "") != want_key:
            continue
        try:
            stamp = time.mktime(time.strptime(str(row.get("ts")), "%Y-%m-%d %H:%M:%S")) * 1000
        except (TypeError, ValueError, OverflowError):
            continue
        if now - stamp > DEDUPE_MS:
            continue
        before = dict(row.get("before") or {})
        after = dict(row.get("after") or {})
        if (str(before.get(field or "value")) == str(local)
                and str(after.get(field or "value")) == str(server)):
            return True
    return False


def rows(store, *, limit: int = 50, include_seen: bool = False) -> list[dict]:
    """最近的偏差记录（默认只看未处理的）。"""
    if store is None:
        return []
    try:
        out = store.mutations(status=STATUS_OPEN, limit=limit)
        if include_seen:
            out += store.mutations(status=STATUS_SEEN, limit=limit)
            out.sort(key=lambda one: (str(one.get("ts") or ""), int(one.get("id") or 0)),
                     reverse=True)
            return out[:limit]
    except Exception:  # noqa: BLE001
        return []
    return out


def counts(store) -> dict:
    """`{"open", "seen"}` —— 面板角标。"""
    out = {"open": 0, "seen": 0}
    if store is None:
        return out
    try:
        out["open"] = len(store.mutations(status=STATUS_OPEN, limit=500))
        out["seen"] = len(store.mutations(status=STATUS_SEEN, limit=500))
    except Exception:  # noqa: BLE001
        return out
    return out


def mark_seen(store, mutation_id: int) -> bool:
    """标成「看过了」——留在库里（排查要历史），只是不再算未处理。"""
    if store is None or not mutation_id:
        return False
    try:
        store.mark_mutation(int(mutation_id), STATUS_SEEN, note="已确认")
        return True
    except Exception:  # noqa: BLE001
        return False


def mark_all_seen(store) -> int:
    """全部标成看过 → 处理了几条。"""
    total = 0
    for row in rows(store, limit=200):
        if mark_seen(store, int(row.get("id") or 0)):
            total += 1
    return total


def _by_action(store, limit: int = 200) -> dict[str, int]:
    """按动作聚合（同一动作反复偏差 = 判据前提可疑）。"""
    tally: dict[str, int] = {}
    for row in rows(store, limit=limit):
        action = str(row.get("endpoint") or "?")
        tally[action] = tally.get(action, 0) + 1
    return tally


def panel_rows(store, *, limit: int = 12) -> list[list[str]]:
    """面板表格行：时间 / 动作 / 目标 / 字段 / 本地 → 服务端 / 码。"""
    out: list[list[str]] = []
    for row in rows(store, limit=limit):
        before = dict(row.get("before") or {})
        after = dict(row.get("after") or {})
        field = next(iter(before), "value")
        note = str(row.get("note") or "")
        code = note.split("｜", 1)[0].replace("code=", "") if note.startswith("code=") else ""
        out.append([
            str(row.get("ts") or ""),
            str(row.get("endpoint") or ""),
            str(row.get("row_key") or ""),
            field,
            f"{before.get(field)} → {after.get(field)}",
            code or "—",
        ])
    return out


def summary(store) -> str:
    data = counts(store)
    if not data["open"]:
        return "数据偏差：没有未处理的（本地值与服务端一致过）"
    tally = _by_action(store)
    worst = sorted(tally.items(), key=lambda kv: -kv[1])[:2]
    detail = "、".join(f"{action}×{count}" for action, count in worst)
    return (f"数据偏差：**{data['open']} 条未处理**（{detail}）—— "
            "同一动作反复出现说明判据前提错了，先去修判据，别调阈值")


# ============================================================================
# 自检（假 Store）
# ============================================================================

class _FakeStore:
    def __init__(self):
        self.records: list[dict] = []
        self._next = 1

    def record_mutation(self, table, key, op, before=None, after=None, *,
                        snapshot_id=None, endpoint="", status="pending", note=""):
        import json

        row_key = "|".join(str(key.get(col)) for col in
                           (("kind", "id") if "kind" in key else tuple(key))) or "—"
        import time as _time

        record = {"id": self._next,
                  "ts": _time.strftime("%Y-%m-%d %H:%M:%S"), "table_name": table,
                  "row_key": row_key, "op": op, "status": status, "endpoint": endpoint,
                  "note": note, "before": dict(before or {}), "after": dict(after or {})}
        self._next += 1
        self.records.append(record)
        return record["id"]

    def mutations(self, status=None, limit=100):
        rows = [dict(r) for r in self.records if status is None or r["status"] == status]
        return rows[:limit]

    def mark_mutation(self, mutation_id, status, note=None):
        for record in self.records:
            if record["id"] == int(mutation_id):
                record["status"] = status


def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check_one(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)))

    store = _FakeStore()
    ident = record(store, action="farm.hive.harvest", table="farm_terrain",
                   key={"kind": "beehives", "id": 9236366803}, field="collect_count",
                   local=100, server=50, code=20046, note="刷新后不一致")
    check_one("偏差能记进台账（本地 100 / 服务端 50 / 码 20046）",
              ident > 0 and store.records[0]["before"]["collect_count"] == 100
              and store.records[0]["after"]["collect_count"] == 50
              and "20046" in store.records[0]["note"],
              str(store.records[0]))

    again = record(store, action="farm.hive.harvest", table="farm_terrain",
                   key={"kind": "beehives", "id": 9236366803}, field="collect_count",
                   local=100, server=50, code=20046)
    check_one("十分钟内同一条偏差不重复记（免得起因一样刷满一屏）", again == 0,
              str(again))

    other = record(store, action="farm.hive.harvest", table="farm_terrain",
                   key={"kind": "beehives", "id": 2}, field="collect_count",
                   local=100, server=80, code=20046)
    check_one("换了目标照样记（去重按「动作 + 目标 + 值」）", other > 0, str(other))

    check_one("未处理数 = 2", counts(store)["open"] == 2, str(counts(store)))
    panel = panel_rows(store)
    check_one("面板行有 6 列（时间/动作/目标/字段/本地→服务端/码）",
              bool(panel) and len(panel[0]) == 6 and panel[0][4] == "100 → 50", str(panel[:1]))
    check_one("按动作聚合（同一动作 2 条）",
              _by_action(store).get("farm.hive.harvest") == 2, str(_by_action(store)))

    check_one("标「看过」后不再算未处理，但记录还在",
              mark_all_seen(store) == 2 and counts(store)["open"] == 0
              and counts(store)["seen"] == 2, str(counts(store)))
    check_one("summary 说清未处理数（干净时也有一句话）",
              "没有未处理" in summary(store), summary(store))

    check_one("拿不到库时返回 0，不抛",
              record(None, action="x", field="f", local=1, server=2) == 0, "")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"lover_drift 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(description="数据偏差台账：本地值 vs 服务端值")
    parser.add_argument("--list", action="store_true", help="看未处理的偏差")
    parser.add_argument("--all", action="store_true", help="连「已看过」一起看")
    parser.add_argument("--seen", action="store_true", help="全部标成看过")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        return selftest()

    import lover_db
    import paths

    store = lover_db.Store(paths.DB_PATH)
    try:
        if args.seen:
            print(f"已标记 {mark_all_seen(store)} 条为「看过」")
        print(summary(store))
        for row in rows(store, limit=30, include_seen=args.all or args.list):
            before, after = dict(row.get("before") or {}), dict(row.get("after") or {})
            field = next(iter(before), "value")
            print(f"  #{row.get('id')} {row.get('ts')} {row.get('endpoint')} "
                  f"{row.get('row_key')} {field}={before.get(field)} → {after.get(field)}"
                  f" ｜ {row.get('note')}")
        return 0
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
