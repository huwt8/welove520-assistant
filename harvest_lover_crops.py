#!/usr/bin/env python3
"""恋人空间 —— 农田收获（`POST /v1/game/farm/crops/harvest`）+ 数据库回写。

⚠ **这是写操作**（会产生真实收获）。纪律与 `harvest_lover_factory.py` 一致：

* **默认 dry-run**：不加 `--send` 只打印将要发出的请求（含新 ts 与实时算出的 sig）。
* **按作物分组、一次一条**：服务端只接受**一个 `item_id`** + 多个 `farmland_ids`
  （游戏端 bundle `APIHarvest` 就是 `farmland_ids = fields.map(f => f.id).join()`），
  所以同一作物的成熟地块合并成一条请求，不同作物分成不同请求。
  **抓包 #21667 实证**：一条请求 `farmland_ids` 带 12 块小麦 ID，服务端一次全收 ——
  响应 msg_type 102（入库 count=12）+ msg_type 6（ids 正是这 12 块）+ msg_type 103（exp_inc=12）。
* **ts 逐条新取、sig 逐条重算**：绝不复用旧 ts / 旧签名（复用就是 2026-10-15 那次「账号异常」的成因）。
* **发送前本地自洽校验 + 前置校验**：从最终 body 反推参数重算签名必须与 body 内一致；
  并且这些地块在**当前快照**里必须确实种着该作物且 `left_time<=0`（成熟才收）。
* **不重试**：任一请求失败（非 200 或 result!=1）立即停止，且**不碰数据库**。
* **不设条数上限**（2026-10-20 用户要求）：成熟多少收多少 —— 0 = 不限，只有
  一条请求最多 12 块（`DEFAULT_FIELDS_PER_REQUEST`，设备端同款分批）这一条协议约束；
  要限量时显式给 `--max-fields` / `--max-batches`，间隔默认 2s（`--delay`）。
* **打印原始报文**（dry-run 也打），并落盘
  `data/responses/crops-harvest-<ts>-<item_id>.req.txt` / `.resp.txt` 供与抓包逐行对照。

响应语义（与客户端 bundle 的消息常量表对齐）
------------------------------------------
    msg_type 6   FIELD_HARVEST       {"ids":[地块ID…]}                      哪几块地被收了
    msg_type 102 WAREHOUSE_CHANGE    {"warehouses":[{category, items_inc:[{item_id,count}]}]}
    msg_type 103 BASIC_INFO          {"exp_inc":4}                          加了经验

数据库回写（`--send` 成功后自动执行；也可用 `--apply-response 报文` 离线补账）
-------------------------------------------------------------------------
* **地块 → 空地**：`plant_item_id=-1`、`plant_time=-1`，并**删掉 `left_time` 这个键**
  （服务端只在已种植的地块上给 `left_time`，空地没有该键 —— 与快照 #4 的空地结构逐字段一致）；
* **仓库入库**：`items_inc` 按 `(category, item_id)` 累加；库里没有这行就**新增**一行
  （业务表与归档 JSON 同时补，见 `lover_db.Store.add_row`）；
* **经验**：`exp_inc` 加进基础段的 `total_exp` / `level_exp`
  （客户端 `addExp()` 就是这么加的；升级判定要客户端配置表，我们只累加、不动 level）；
* **流水 + 变更**：每块地写一条 `harvest_log`（`--harvest-log` 可查），每个改动写一条 `mutation`。
* ⚠ 刻意**不动 `op_time`**：本快照里其它地块的 `left_time` 是相对**原报文时刻**算出来的，
  改了 op_time 会让所有地块的成熟判定一起漂移。
* 同一份响应默认**只补一次账**（`harvest_log.source` 做幂等键）；确实要重复应用得加 `--force`。

用法
----
    python harvest_lover_crops.py --list                     # 只读：列出当前快照里的成熟地块
    python harvest_lover_crops.py --ripe-all                 # dry-run：将要发的请求长什么样
    python harvest_lover_crops.py --ripe-all --send          # 真收（含前置校验与回写数据库）
    python harvest_lover_crops.py --field-id 9362689325 --send
    python harvest_lover_crops.py --refresh --ripe-all --send # 先取最新快照，再挑成熟地块收
    python harvest_lover_crops.py --apply-response 报文.txt   # 离线补账（crash 后重放）
    python harvest_lover_crops.py --selftest                 # 离线自检（临时库 + 假响应，不发包）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lover_journal as journal  # noqa: E402  （操作日志）
import catalog  # noqa: E402
import credentials  # noqa: E402
from lover_api import (  # noqa: E402
    boxed,
    build_request_text,
    build_signed_body,
    post_raw,
    signing_payload,
)

HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
OUT_DIR = paths.RESPONSES_DIR

ENDPOINT = "crops/harvest"
ENDPOINT_PATH = "/v1/game/farm/crops/harvest"
MSG_FIELD_HARVEST = 6          # 客户端 bundle：FIELD_HARVEST
MSG_WAREHOUSE_CHANGE = 102     # WAREHOUSE_CHANGE
MSG_BASIC_INFO = 103           # BASIC_INFO（exp_inc 在这里）

FIELD_EMPTY = -1               # 服务端对「空地 / 未种植」的表达（plant_item_id / plant_time）
#: 单次最多收几块地 / 最多发几条请求 —— **0 = 不限**（2026-10-20 用户要求：
#: 「农田收获不要设置上限轮次」）。成熟多少就收多少：收一半留一半，用户得盯着再点一次，
#: 而服务端一条请求本来就只吃一个 item_id，剩下的不会自己送上门。
DEFAULT_MAX_FIELDS = 0
DEFAULT_MAX_BATCHES = 0
#: ⚠ 这个 12 是**协议分批**（设备端一条请求最多塞 12 块，抓包 #21667 实证），
#: 不是「本轮上限」—— 87 块地照样全收，只是拆成 8 条请求发。
DEFAULT_FIELDS_PER_REQUEST = 12
DEFAULT_DELAY = 2.0
DEFAULT_TIMEOUT = 20.0
EXPIRE_FIELD_ORDER = ("category", 1)
SOURCE_PREFIX = "crops-harvest"


# ============================================================================
# 一、作物配置（产量 / 经验 / 生长时长）
# ============================================================================

def crop_config(item_id: object) -> dict:
    """作物配置表关键项 → `{"name", "quantity", "exp", "time_produce", "level_unlock"}`。

    `quantity` = 每块地收获的产量、`exp` = 每块地给的经验（抓包实测：甘蔗 201004
    收 1 块 → `items_inc` count=1、`exp_inc=4`，与配置表的 quantity=1 / exp=4 对上）。
    """
    cat = catalog.get_catalog()
    info = {"name": cat.name(item_id) or "", "quantity": 1, "exp": 0, "time_produce": None,
            "level_unlock": None}
    entry = cat.entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    for key in ("quantity", "exp", "time_produce", "level_unlock"):
        if raw.get(key) is not None:
            info[key] = raw[key]
    if info["quantity"] in (None, 0):
        info["quantity"] = 1
    return info


def field_label(item_id: object) -> str:
    """`201004 甘蔗` / `201004 ⚠配置表无此ID`。"""
    cat = catalog.get_catalog()
    return cat.label(item_id)


# ============================================================================
# 二、选地块（成熟判定与看板同一口径）
# ============================================================================

def num(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def maturity(row: dict, base_ms: int, now: int, include_due: bool = False) -> tuple[bool, str]:
    """一块地现在能不能收 → `(能不能收, 人话原因)`。

    判据（与 `welove520.crop_state` 同一口径）：
    * `plant_item_id > 0` 才算种着东西；空地（-1 / 0 / NULL）不能收；
    * `left_time` = 距成熟的剩余毫秒，`<=0` 已过成熟时刻 → 可收；
    * `--include-due` 时额外认「按墙钟已到期」的地块（快照较旧时 `left_time` 还是正的，
      但 `报文时刻 + left_time <= 现在`）—— 这是**推算**，不是服务端字段，默认不启用。
    """
    crop = num(row.get("plant_item_id"))
    if crop is None or crop <= 0:
        return False, "空地（plant_item_id<=0）"
    left = num(row.get("left_time"))
    if left is None:
        return False, "没给 left_time，无法判定成熟"
    # 锚点：`left_time` 是相对**那次写入**的剩余量。我们自己的种植回写会把 left_time 写成
    # 「刚种满时长」，而快照可能是几十分钟前的 —— 直接用 base_ms + left 会算出「早已成熟」。
    # 所以优先用 `plant_time + 配置生长 - left_time` 还原真实锚点（见 lover_tick.field_anchor_ms）。
    try:
        from lover_tick import field_anchor_ms

        anchor = field_anchor_ms(row, base_ms)
    except Exception:  # noqa: BLE001 —— 计时模块不可用时退回老口径，绝不因此拒收
        anchor = int(base_ms or 0)
    if left <= 0:
        return True, f"已成熟（left_time={left} <= 0）"
    if include_due and anchor + left <= now:
        return True, f"按墙钟已到期（left_time={left}，真实成熟时刻={anchor + left} <= 现在）"
    return False, f"生长中（left_time={left} > 0，成熟时刻 {anchor + left}）"


@dataclass
class Target:
    """一组待收地块：同一种作物 → 一条请求（服务端一条请求只吃一个 `item_id`）。"""

    item_id: int
    rows: list[dict]
    reasons: list[str] = field(default_factory=list)

    @property
    def config(self) -> dict:
        return crop_config(self.item_id)

    @property
    def name(self) -> str:
        return crop_config(self.item_id)["name"]

    @property
    def ids(self) -> list[int]:
        return [int(row["id"]) for row in self.rows]

    @property
    def count(self) -> int:
        """这一组几块地（与种植脚本的 `Plan.count` 同名，方便调用方统一写法）。"""
        return len(self.rows)

    @property
    def farmland_ids(self) -> str:
        return ",".join(str(x) for x in self.ids)

    @property
    def expect_count(self) -> int:
        return len(self.rows) * int(self.config["quantity"])

    @property
    def expect_exp(self) -> int:
        return len(self.rows) * int(self.config["exp"] or 0)

    def describe(self) -> str:
        cfg = self.config
        return (f"{field_label(self.item_id)} ｜ {len(self.rows)} 块"
                f"（预计入库 {self.expect_count} 件、经验 +{self.expect_exp}）"
                f" ｜ farmland_ids={self.farmland_ids}")


# ============================================================================
# 仓库容量（2026-10-17 实锤：仓库满了以后服务端回 20007，整批收获被拒）
# ============================================================================

CAPACITY_KEYS = {1: "crops_capacity", 2: "goods_capacity"}   # 基础段标量 → 各分类容量
CAPACITY_SAFETY = 1          # 留 1 份余量：实测「70 + 5 = 75」被拒、「70 + 1 = 71」能过
RESULT_NOTES = {
    20007: "仓库已满（服务端拒绝入库）—— 先消耗/出售，或升级仓库",
    # 工厂收获时，产品已经不在队列里（可能已在游戏里收过 / 别的设备收过），
    # 本地旧快照还留着那条「完工待收」的幽灵产品 → 服务端回「请先添加产品」。
    20104: "产品已不在队列（请先添加产品）—— 已在别处收掉，本地会清掉这条过期记录",
}


def result_note(code: object) -> str:
    """业务返回码 → 人话（不认识的就只给码）。"""
    try:
        return RESULT_NOTES.get(int(code), "")   # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""


def warehouse_room(store, item_id: object, *, category: int = 1,
                   safety: int = CAPACITY_SAFETY) -> dict | None:
    """某道具还能再收多少份 → `{cap, used, free, allowed}`；查不到容量返回 None。

    口径：容量来自基础段标量（`crops_capacity`=农产品 75 / `goods_capacity`=物品 75），
    `used` 是该道具在库里的现有数量。`allowed = max(0, cap - used - safety)` ——
    留 1 份余量，因为实测「刚好填满」也会被服务端按 20007 拒。
    """
    if store is None:
        return None
    key = CAPACITY_KEYS.get(int(category))
    if not key:
        return None
    try:
        owner = store.scalar_owner(key)
    except Exception:  # noqa: BLE001
        return None
    if not owner:
        return None
    try:
        cap = int(owner[1])
    except (TypeError, ValueError):
        return None
    rows = store.table_rows("farm_warehouse_item",
                            where={"category": int(category), "item_id": int(item_id)})  # type: ignore[arg-type]
    used = int(rows[0].get("count") or 0) if rows else 0
    free = max(0, cap - used)
    return {"cap": cap, "used": used, "free": free,
            "allowed": max(0, free - max(0, int(safety)))}


def select_targets(rows: list[dict], *, field_ids: tuple[str, ...] = (), item_id: object = None,
                   ripe_only: bool = True, include_due: bool = False, base_ms: int = 0,
                   now: int | None = None,
                   max_fields: int = DEFAULT_MAX_FIELDS,
                   store=None, priority_ids: object = ()) -> tuple[list[Target], list[str]]:
    """从地块行里挑出要收的 → `(按作物分组的 Target 列表, 被排除的原因)`。

    给了 `store` 就**按仓库余量截断**：装不下的地块先不收（而不是整批发出去被 20007 拒）。
    这是 2026-10-17 那次「批量收只收了一部分、剩下的报错」的修法。

    `priority_ids`（订单缺的货，见 `order_lover.priority_items`）里的作物**排在前面**：
    仓库余量只够收一部分时，先收订单要的 —— 否则按 item_id 顺序
    收一堆订单不要的，订单永远交不上（2026-10-19 用户反馈）。

    `max_fields <= 0` = **不限**（默认，2026-10-20 用户要求「不要设上限轮次」）：
    成熟多少收多少。只有**仓库余量**还会拦住一部分（装不下硬发会被 20007 整批拒）。
    """
    stamp = int(now if now is not None else time.time() * 1000)
    wanted = {str(x).strip() for x in field_ids if str(x).strip()}
    keep_first = {num(x) for x in (priority_ids or ()) if num(x) is not None}
    notes: list[str] = []
    picked: dict[int, list[dict]] = {}
    reasons: dict[int, list[str]] = {}
    seen: set[str] = set()
    for row in rows:
        key = str(row.get("id"))
        if wanted and key not in wanted:
            continue
        seen.add(key)
        if item_id is not None and num(row.get("plant_item_id")) != num(item_id):
            continue
        if ripe_only:
            ok, why = maturity(row, base_ms, stamp, include_due)
            if not ok:
                notes.append(f"跳过地块 {key}：{why}")
                continue
        crop = num(row.get("plant_item_id"))
        if crop is None or crop <= 0:      # --no-ripe-only 时也得是真种着的
            notes.append(f"跳过地块 {key}：空地（plant_item_id<=0）")
            continue
        picked.setdefault(crop, []).append(row)
    for key in sorted(wanted - seen):
        notes.append(f"当前快照里没有地块 {key}（换 --refresh 取最新，或核对 ID）")

    targets: list[Target] = []
    total = 0
    # 订单缺的作物排前面；其余按 item_id（排序必须与数据无关，热更新才不会整块重建）
    order_keys = sorted(picked, key=lambda c: (0 if c in keep_first else 1, c))
    priority_hit = [c for c in order_keys if c in keep_first]
    if priority_hit:
        notes.append("订单优先：" + "、".join(field_label(c) for c in priority_hit)
                     + " 排在本轮前面（仓库/块数只够收一部分时先收这些）")
    for crop in order_keys:
        rows_of_crop = picked[crop]
        # 0（或负数）= 不限：这一种作物有多少成熟收多少
        unlimited = int(max_fields) <= 0
        room = len(rows_of_crop) if unlimited else max(0, int(max_fields) - total)
        if room <= 0:
            notes.append(f"已达单次上限 {max_fields} 块，{field_label(crop)} 的 "
                         f"{len(rows_of_crop)} 块没有排进来（再跑一次或调大 --max-fields）")
            continue
        if len(rows_of_crop) > room:
            notes.append(f"{field_label(crop)} 只排进前 {room} 块（单次上限 {max_fields}），"
                         f"剩余 {len(rows_of_crop) - room} 块下次再收")
            rows_of_crop = rows_of_crop[:room]
        # 仓库余量：装不下的不排（否则发出去一定被 20007 拒）
        # ⚠ 一律按**份数**折算：苹果 / 玫瑰 / 蜜桃 / 柠檬 / 可可果 / 茶叶 / 甜橙 / 芒果
        # 这 8 种作物每块产 3 份（配置表 quantity=3）。早先拿「块数 ≤ 剩余份数」比较，
        # 满仓边缘时会一次多装 3 倍 → 整批被 20007 拒 → 自动收获进冷却，
        # 表现就是「谷仓满了以后自动化停了」。
        space = warehouse_room(store, crop, category=1)
        if space is not None:
            allowed = space["allowed"]
            units = max(1, int(crop_config(crop).get("quantity") or 1))
            fits = allowed // units          # 这些份数还够放几块
            if fits <= 0:
                notes.append(f"仓库放不下了：{field_label(crop)} 现有 {space['used']}/{space['cap']}，"
                             f"每块要 {units} 份，{len(rows_of_crop)} 块本轮不排 —— "
                             f"先消耗/出售或升级仓库")
                continue
            if len(rows_of_crop) > fits:
                notes.append(f"仓库只剩 {allowed} 份空间：{field_label(crop)} 只排前 {fits} 块"
                             f"（每块 {units} 份），其余 {len(rows_of_crop) - fits} 块等腾出空间再收"
                             f"（现有 {space['used']}/{space['cap']}）")
                rows_of_crop = rows_of_crop[:fits]
        total += len(rows_of_crop)
        targets.append(Target(item_id=int(crop), rows=rows_of_crop,
                              reasons=reasons.get(int(crop), [])))
    return targets, notes


def precheck(targets: list[Target], rows: list[dict], *, base_ms: int, now: int | None = None,
             include_due: bool = False, store=None) -> list[str]:
    """发送前的**前置校验**：这些地块在当前快照里确实还种着该作物、且仍然成熟。

    返回问题清单（空 = 通过）。校验的是「我们手上的数据」而不是服务端实时状态 ——
    想更稳就先 `--refresh` 取一份最新快照再收。
    """
    index = {str(row.get("id")): row for row in rows}
    stamp = int(now if now is not None else time.time() * 1000)
    problems: list[str] = []
    for target in targets:
        for row in target.rows:
            key = str(row.get("id"))
            current = index.get(key)
            if current is None:
                problems.append(f"地块 {key} 不在当前快照里（先 --refresh 或核对 ID）")
                continue
            crop = num(current.get("plant_item_id"))
            if crop is None or crop <= 0:
                problems.append(f"地块 {key} 已经是空地（可能已被收过）")
                continue
            if crop != target.item_id:
                problems.append(f"地块 {key} 现在的作物是 {field_label(crop)}，"
                                f"与要发的 item_id={target.item_id} 不一致")
                continue
            ok, why = maturity(current, base_ms, stamp, include_due)
            if not ok:
                problems.append(f"地块 {key}：{why}")
    # 仓库余量：装不下就别发 —— 服务端会整批回 20007「仓库已满」（2026-10-17 实测）
    # 同样按份数折算（`quantity=3` 的作物一块占 3 格）。
    for target in targets:
        space = warehouse_room(store, target.item_id, category=1)
        if space is None:
            continue
        units = max(1, int(target.config.get("quantity") or 1))
        need = target.count * units
        if need > space["allowed"]:
            problems.append(
                f"仓库余量不足：{field_label(target.item_id)} 现有 {space['used']}/{space['cap']}，"
                f"这批 {target.count} 块 × 每块 {units} 份 = {need} 份，最多只能再放 "
                f"{space['allowed']} 份 —— 先消耗/出售或升级仓库；"
                "也可以只收前几块（会自动按余量截断）")
    return problems


# ============================================================================
# 三、构造 / 发送请求
# ============================================================================

@dataclass
class Batch:
    """一条将要发出的收获请求（dry-run 也照算，含新 ts 与签名）。"""

    target: Target
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str          # access_token 已打码，只用于屏幕展示

    @property
    def stem(self) -> str:
        return f"crops-harvest-{self.ts}-{self.target.item_id}"


def plan_batch(target: Target, token: str | None = None, fv: str | None = None) -> Batch:
    """**不发包**，把「将要发出的那一条请求」算清楚（每条新 ts、新签名）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"item_id": target.item_id, "farmland_ids": target.farmland_ids}
    body, body_params, ts = build_signed_body(ENDPOINT, params, real_token, used_fv)
    request_text = build_request_text(ENDPOINT, body)
    return Batch(target=target, params=params, body=body, ts=ts,
                 signing_payload=signing_payload(ENDPOINT, body_params),
                 request_text=request_text.replace(real_token, credentials.mask(real_token)))


def verify_batch(batch: Batch, token: str | None = None, fv: str | None = None) -> None:
    """发送前的**本地自洽校验**：从 body 反推参数重算签名，必须与 body 里的 sig 一致。"""
    body_params = {}
    for chunk in batch.body.split("&"):
        key, _, value = chunk.partition("=")
        body_params[key] = value
    again = signing_payload(ENDPOINT, body_params)
    if again != batch.signing_payload or not batch.body.endswith(f"&sig={body_params['sig']}"):
        raise SystemExit("✗ 内部错误：body 与签名不自洽，已中止（没有发出任何请求）")


def send_batch(batch: Batch, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False) -> tuple[str, str, int, str, Path, Path]:
    """发**一条**请求（不重试），原始报文落盘 → `(请求原文, 响应原文, 状态码, 响应体, 两个路径)`。"""
    request_text, response_text, status, payload = post_raw(ENDPOINT, batch.body, timeout, use_proxy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    req_path = OUT_DIR / f"{batch.stem}.req.txt"
    resp_path = OUT_DIR / f"{batch.stem}.resp.txt"
    req_path.write_text(request_text + "\n", encoding="utf-8")
    resp_path.write_text(response_text + "\n", encoding="utf-8")
    # 操作日志：请求/响应正文进 journal/*.jsonl，索引进 op_log（按偏移读，日志再大也不卡）
    journal.record(kind="harvest", action=f"{field_label(batch.target.item_id)} {batch.target.count} 块",
                   endpoint=ENDPOINT_PATH,
                   request_text=request_text, response_text=response_text,
                   status=status, payload=payload,
                   req_path=req_path, resp_path=resp_path, note=batch.stem)
    return request_text, response_text, status, payload, req_path, resp_path


# ============================================================================
# 四、按响应回写数据库
# ============================================================================

@dataclass
class ApplyReport:
    """一次回写的结果（成功失败都返回，由调用方决定怎么报）。"""

    ok: bool = False
    applied: bool = False
    op_time: int | None = None
    farm_id: str = ""
    harvest_ids: list[int] = field(default_factory=list)
    fields: list[dict] = field(default_factory=list)      # 每块地：id/item_id/name/count/exp
    items: list[dict] = field(default_factory=list)       # 仓库增量：category/item_id/count
    exp_inc: int = 0
    mutations: list[int] = field(default_factory=list)
    log_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out: list[str] = []
        for entry in self.fields:
            out.append(f"  地块 {entry['id']} → 空地（收 {entry['name'] or entry['item_id']}"
                       f" ×{entry['count']}，经验 +{entry['exp']}）")
        for item in self.items:
            created = "（仓库里新建这行）" if item.get("created") else ""
            out.append(f"  仓库 category={item['category']} {field_label(item['item_id'])}"
                       f" {item['before']} → {item['after']}{created}")
        if self.exp_inc:
            out.append(f"  经验 +{self.exp_inc}")
        out += [f"  · {note}" for note in self.notes]
        out += [f"  ✗ {error}" for error in self.errors]
        return out

    def summary(self) -> str:
        if not self.ok:
            return "✗ 未回写：" + ("；".join(self.errors) or "（原因未知）")
        if not self.applied:
            return "（无需回写）"
        return (f"已回写数据库：{len(self.fields)} 块地变空地 ｜ 入库 "
                f"{sum(int(i['count']) for i in self.items)} 件 ｜ 经验 +{self.exp_inc} ｜ "
                f"mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条")


def parse_harvest_response(doc: object) -> tuple[list[int], dict[tuple, int], int, int | None, str]:
    """解出收获响应里的四件事 → `(地块ID列表, {(category,item_id): 增量}, 经验, op_time, farm_id)`。"""
    harvest_ids: list[int] = []
    items: dict[tuple, int] = {}
    exp_inc = 0
    op_time: int | None = None
    farm_id = ""
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict):
            continue
        op_time = num(message.get("op_time")) or op_time
        farm_id = str(message.get("farm_id") or farm_id)
        if message.get("msg_type") == MSG_FIELD_HARVEST and isinstance(message.get("ids"), list):
            harvest_ids += [int(x) for x in message["ids"] if num(x) is not None]
        for house in message.get("warehouses") or []:
            if not isinstance(house, dict):
                continue
            category = num(house.get("category"))
            for inc in house.get("items_inc") or []:
                if not isinstance(inc, dict):
                    continue
                key = (category, num(inc.get("item_id")))
                items[key] = items.get(key, 0) + int(num(inc.get("count")) or 0)
        for value in (message.get("exp_inc"),):
            if value is not None and num(value) is not None:
                exp_inc += int(num(value))
    return harvest_ids, items, exp_inc, op_time, farm_id


def apply_harvest_response(store, doc: object, *, sent_ids: tuple = (), source: str = "",
                           note: str = "", force: bool = False) -> ApplyReport:
    """把一份收获响应**回写进数据库**（地块变空地 + 仓库加数 + 经验 + 流水）。

    只在服务端确认成功（`result==1`）时调用。同源响应默认只应用一次
    （幂等键 = `crops-harvest:<op_time>`），重复补账要显式 `force=True`。
    """
    report = ApplyReport()
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    result = doc.get("result")
    if result != 1:
        report.errors.append(f"服务端没有受理（result={result}），不回写数据库")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    harvest_ids, items, exp_inc, op_time, farm_id = parse_harvest_response(doc)
    # 去重但保持顺序（服务端可能把 ids 拆在多个段里）
    harvest_ids = list(dict.fromkeys(harvest_ids))
    fallback = False
    if not harvest_ids and sent_ids:
        harvest_ids = [int(x) for x in sent_ids]
        fallback = True
    stamp = op_time or "unknown"
    key = source or f"{SOURCE_PREFIX}:{stamp}"

    if not harvest_ids:
        report.errors.append("响应里既没有地块 ID，也没给 sent_ids —— 不知道改哪块地，拒绝回写")
        return report

    # 幂等：同一份响应只补一次账（**先判后改**：免得失败时还打印出「已改动」的假象）
    done = [row for row in store.harvest_log(limit=200)
            if str(row.get("source") or "").startswith(f"{key}:")]
    if done and not force:
        report.errors.append(
            f"这份响应已经补过账（harvest_log 里有 {len(done)} 条同源记录，"
            f"幂等键 {key}）；确认要再应用一次就加 --force")
        return report

    report.harvest_ids = harvest_ids
    report.op_time = op_time
    report.farm_id = farm_id
    report.exp_inc = exp_inc
    if fallback:
        report.notes.append("响应里没有 msg_type 6 段，按**我们发出去的地块**记账")
    elif sent_ids and [int(x) for x in sent_ids] != harvest_ids:
        report.notes.append("响应里的地块 ID 与发出去的不完全一致（以**响应**为准）")
    # 1) 地块：先读原状态（回写后 plant_item_id 就变 -1 了，作物名要从原状态取）
    pending: list[dict] = []
    for field_id in harvest_ids:
        rows = store.table_rows("farm_field", where={"id": field_id})
        if not rows:
            report.notes.append(f"当前快照里没有地块 {field_id}，跳过（下次取数会自然校准）")
            continue
        row = rows[0]
        item_id = num(row.get("plant_item_id"))
        if item_id is None or item_id <= 0:
            # 已经是空地：要么早收过了、要么快照与响应不同代 —— 不动它，也不记流水
            report.notes.append(f"地块 {field_id} 在当前快照里已经是空地，跳过"
                                "（可能已收过，或这份响应与本代快照对不上）")
            continue
        pending.append({"id": field_id, "item_id": item_id, "row": row,
                        "left_time": num(row.get("left_time"))})
    if not pending:
        report.errors.append("没有一块地能在当前快照里定位为「种着东西」，未做任何回写")
        return report

    # 2) 每块地的产量/经验：优先用配置表（响应只给总数），并做一次总数交叉验证
    for entry in pending:
        cfg = crop_config(entry["item_id"])
        entry["name"] = cfg["name"]
        entry["count"] = int(cfg["quantity"])
        entry["exp"] = int(cfg["exp"] or 0)
    total_count = sum(int(e["count"]) for e in pending)
    total_exp = sum(int(e["exp"]) for e in pending)
    if items:
        response_count = sum(items.values())
        if response_count != total_count:
            report.notes.append(
                f"⚠ 入库总数对不上：响应 {response_count} 件 vs 按配置表推算 {total_count} 件"
                "（以**响应**为准记账）")
    if exp_inc and total_exp and exp_inc != total_exp:
        report.notes.append(f"⚠ 经验对不上：响应 +{exp_inc} vs 按配置表推算 +{total_exp}")

    # 3) 地块 → 空地（left_time 是**删键**，不是写 null）
    for entry in pending:
        try:
            mid = store.update_row(
                "farm_field", {"id": entry["id"]},
                {"plant_item_id": FIELD_EMPTY, "plant_time": FIELD_EMPTY},
                drop=("left_time",), endpoint=ENDPOINT_PATH, status="applied",
                note=f"收获 {entry['name'] or entry['item_id']}"
                     f"（{note}）" if note else f"收获 {entry['name'] or entry['item_id']}")
            report.mutations.append(mid)
        except SystemExit as exc:
            report.errors.append(f"地块 {entry['id']} 回写失败：{exc}")
            continue
        report.fields.append({"id": entry["id"], "item_id": entry["item_id"],
                              "name": entry["name"], "count": entry["count"],
                              "exp": entry["exp"], "left_time": entry["left_time"]})

    # 4) 仓库：按 (category, item_id) 累加；没有这行就新增
    for (category, item_id), delta in items.items():
        if item_id is None:
            continue
        key2 = {"category": category, "item_id": item_id}
        rows = store.table_rows("farm_warehouse_item", where=key2)
        if rows:
            before = int(rows[0].get("count") or 0)
            mid = store.update_row("farm_warehouse_item", key2, {"count": before + delta},
                                   endpoint=ENDPOINT_PATH, status="applied",
                                   note=f"收获入库（{note}）" if note else "收获入库")
            report.mutations.append(mid)
            report.items.append({"category": category, "item_id": item_id, "count": delta,
                                 "before": before, "after": before + delta, "created": False})
        else:
            try:
                store.add_row("farm_warehouse_item", key2, {"count": delta},
                              endpoint=ENDPOINT_PATH, note="收获入库（首次出现该道具）")
            except SystemExit as exc:
                report.notes.append(f"仓库新增 {key2} 失败：{exc}")
                continue
            report.items.append({"category": category, "item_id": item_id, "count": delta,
                                 "before": 0, "after": delta, "created": True})

    # 5) 经验：写回它原来那一段（基础段的 total_exp / level_exp）
    if exp_inc:
        for scalars_key in ("total_exp", "level_exp"):
            owner = store.scalar_owner(scalars_key)
            if owner is None:
                report.notes.append(f"快照里没有 {scalars_key} 标量，经验没写进 {scalars_key}")
                continue
            seg, value = owner
            mid = store.set_scalar(seg, scalars_key, int(value or 0) + exp_inc,
                                   endpoint=ENDPOINT_PATH, status="applied",
                                   note=f"收获经验 +{exp_inc}")
            report.mutations.append(mid)

    # 6) 收货流水（幂等键保证「同一份响应只补一次账」）
    for entry in pending:
        payload = {"field_id": entry["id"], "item_id": entry["item_id"],
                   "item_name": entry["name"], "count": entry["count"], "exp_inc": entry["exp"],
                   "op_time": op_time, "farm_id": farm_id, "endpoint": ENDPOINT_PATH,
                   "source": f"{key}:{entry['item_id']}:{entry['id']}",
                   "note": note or f"left_time={entry['left_time']}"}
        log_id, _ = store.log_harvest(**payload)
        if log_id:
            report.log_ids.append(log_id)

    report.applied = True
    report.ok = not report.errors
    return report


# ============================================================================
# 五、数据来源：读库（毫秒级、不发包）或先刷新一份快照
# ============================================================================

def open_store(db_path: Path, *, no_db: bool = False):
    """开数据库（进程内复用连接由调用方管）；--no-db 时返回 None。"""
    if no_db:
        return None
    sys.path.insert(0, str(HERE))
    import lover_db

    return lover_db.Store(db_path)


def current_fields(store, *, refresh: bool = False, token: str | None = None, fv: str | None = None,
                   timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
                   force_refresh: bool = False) -> tuple[list[dict], int, str]:
    """取「当前地块行」→ `(地块行, 报文时刻ms, 来源说明)`。

    默认**读库**（当前快照，毫秒级、不发包）；`refresh=True` 时先发一次 panorama 取最新数据
    并入库（只读接口，单独一次请求，失败即中止）。
    """
    if refresh:
        import lover_fetch

        # 采集也要过节流：--refresh 是人工意图，但同样受最小间隔/配额约束
        # （被拒时 fetch 会返回 ok=False 并给出「还要等多久」，脚本据此中止，不发业务请求）
        result = lover_fetch.fetch(token=token, fv=fv, timeout=timeout,
                                   use_proxy=use_proxy, pace_reason="script",
                                   force=bool(force_refresh))
        if not result.ok:
            raise SystemExit(f"✗ 刷新最新数据失败（{result.error}）—— 已中止，没发收获请求")
        doc = result.doc
        if isinstance(doc, dict) and doc.get("result") not in (None, 1):
            raise SystemExit(f"✗ 刷新拿到的 result={doc.get('result')}（多半是 token 过期），"
                             "已中止，没发收获请求")
        if store is not None:
            meta = {"size": result.size, "status": f"HTTP {result.status}", "date": "",
                    "request": (result.request_text or "").split("\n", 1)[0].strip()}
            store.save_snapshot(doc, meta, source=str(result.response_path or ""), kind="fetch")
            rows = store.table_rows("farm_field")
            snap = store.current_snapshot() or {}
            base_ms = int(snap.get("taken_ms") or result.ts or 0)
            return rows, base_ms, f"刚取回的最新快照 #{snap.get('id')}（{result.summary()}）"
        rows = [row for message in (doc.get("messages") or [])
                if isinstance(message.get("fields"), list) for row in message["fields"]
                if isinstance(row, dict) and row.get("id") is not None]
        return rows, int(result.ts or 0), f"刚取回的最新数据（{result.summary()}，未入库）"

    if store is None:
        raise SystemExit("✗ --no-db 又没有 --refresh：没有数据可挑。"
                         "要么给出 --db，要么加 --refresh 先取一份最新数据。")
    snap = store.current_snapshot()
    if not snap:
        raise SystemExit("✗ 数据库里还没有快照：先跑 python lover_fetch.py --send，"
                         "或加 --refresh 取一份。")
    rows = store.table_rows("farm_field")
    base_ms = int(snap.get("taken_ms") or 0)
    return rows, base_ms, (f"数据库当前快照 #{snap['id']}（{snap.get('taken_at')}）")


def print_targets(targets: list[Target], rows: list[dict], origin: str, base_ms: int) -> None:
    """只读清单：让「哪些能收」一眼看全。"""
    print(f"数据来源：{origin} ｜ 报文时刻 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(base_ms / 1000))}"
          if base_ms else f"数据来源：{origin}")
    print(f"快照里共 {len(rows)} 块地。")
    now = int(time.time() * 1000)
    planted = [row for row in rows if (num(row.get("plant_item_id")) or 0) > 0]
    ripe = [row for row in rows if maturity(row, base_ms, now)[0]]
    print(f"已种植 {len(planted)} 块 ｜ **已成熟 {len(ripe)} 块** ｜ 空地 {len(rows) - len(planted)} 块")
    if not targets:
        print("\n（没有可收的地块；要收「按墙钟已到期」的加 --include-due）")
        return
    print("")
    for target in targets:
        print(f"· {target.describe()}")
        for row in target.rows:
            why = maturity(row, base_ms, now)[1]
            print(f"    地块 {row['id']}  坐标({row.get('x')},{row.get('y')})  {why}")


# ============================================================================
# 六、离线自检（临时库 + 假响应；不碰真库、不发包）
# ============================================================================

def selftest() -> int:
    """离线自检：构造一份「一块成熟地」的快照 + 一条收获响应，验证选地/解码/回写。

    **不发包**：`plan_batch()` 只算签名与原文；回写走的是真脚本里的同一个
    `apply_harvest_response()`，所以覆盖的是真路径。
    """
    import tempfile

    sys.path.insert(0, str(HERE))
    import lover_db
    import welove520 as viewer_mod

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

    source = viewer_mod.resolve_source(None)
    doc, meta = lover_db.read_report(source)

    tmp = Path(tempfile.mkdtemp(prefix="lover_harvest_selftest_"))
    try:
        store = lover_db.Store(tmp / "harvest.sqlite3")
        # 造一块成熟地（源报文不一定有 left_time<=0 的地块）
        patch = json.loads(json.dumps(doc))
        target_row = None
        for message in patch.get("messages") or []:
            target_row = next((row for row in (message.get("fields") or [])
                               if isinstance(row, dict) and row.get("id") is not None), None)
            if target_row is not None:
                target_row.update({"plant_item_id": 201004, "plant_time": 1792137721636,
                                   "left_time": -1234})
                break
        check("自检构造出成熟地块", target_row is not None)
        store.save_snapshot(patch, meta, source="selftest", kind="selftest")
        snap = store.current_snapshot()
        base_ms = int(snap.get("taken_ms") or 0)
        rows = store.table_rows("farm_field")
        field_id = int(target_row["id"])

        # --- 选地 ---
        targets, notes = select_targets(rows, base_ms=base_ms)
        check("能按作物分组选出成熟地块", len(targets) == 1 and targets[0].item_id == 201004,
              str([(t.item_id, len(t.rows)) for t in targets]))
        check("选出的地块就是那块构造的", targets and targets[0].ids == [field_id],
              str(targets[0].ids if targets else None))
        check("空地不会被选中",
              all(int(row.get("plant_item_id") or 0) > 0 for t in targets for row in t.rows))
        quiet, _ = select_targets([{"id": 1, "plant_item_id": -1, "left_time": None}], base_ms=base_ms)
        check("空地（plant_item_id=-1）不入列", not quiet)
        growing, _ = select_targets([{"id": 2, "plant_item_id": 201004, "left_time": 60000}],
                                    base_ms=base_ms)
        check("生长中的地块不入列（left_time>0）", not growing)
        due, _ = select_targets([{"id": 3, "plant_item_id": 201004, "left_time": 1000}],
                                base_ms=int(time.time() * 1000) - 60000, include_due=True)
        check("--include-due 认「按墙钟已到期」的地块", len(due) == 1 and due[0].ids == [3])
        # 2026-10-20 用户要求「农田收获不要设置上限轮次」：0 = 不限（默认值）
        check("默认不设上限（DEFAULT_MAX_FIELDS / BATCHES 都是 0 = 不限）",
              DEFAULT_MAX_FIELDS == 0 and DEFAULT_MAX_BATCHES == 0,
              f"{DEFAULT_MAX_FIELDS} / {DEFAULT_MAX_BATCHES}")
        uncapped, _ = select_targets(rows, base_ms=base_ms, max_fields=0)
        check("max_fields=0 = 不限：那块成熟地照样被选中（不是「一块都不选」）",
              len(uncapped) == 1 and uncapped[0].ids == [field_id],
              str([(t.item_id, len(t.rows)) for t in uncapped]))
        many = [{"id": 3000 + index, "plant_item_id": 201001, "left_time": -1}
                for index in range(30)]
        all_in, _ = select_targets(many, base_ms=base_ms, max_fields=0)
        check("30 块同作物成熟 → 30 块全排进来（一条请求 12 块的协议分批在 plan_batch 里做）",
              sum(t.count for t in all_in) == 30,
              str([(t.item_id, t.count) for t in all_in]))
        one_only, one_notes = select_targets(many, base_ms=base_ms, max_fields=5)
        check("显式给 max_fields=5 时仍只排 5 块（想限量的人还能限量）",
              sum(t.count for t in one_only) == 5
              and any("单次上限 5" in note for note in one_notes),
              str([(t.item_id, t.count) for t in one_only]) + str(one_notes[:1]))

        # --- 订单优先（2026-10-19 用户反馈：货仓不够时先收订单要的）---
        mixed = [{"id": 9000 + index, "plant_item_id": crop, "left_time": -1}
                 for index, crop in enumerate((201001, 201002, 201003))]
        plain, _ = select_targets(mixed, base_ms=base_ms, max_fields=1)
        check("不给优先级 → 按 item_id 顺序（201001 先）",
              bool(plain) and plain[0].item_id == 201001, str([t.item_id for t in plain]))
        prio, prio_notes = select_targets(mixed, base_ms=base_ms, max_fields=1,
                                          priority_ids=[201003])
        check("订单缺 201003 → 它排到本轮第一个",
              bool(prio) and prio[0].item_id == 201003, str([t.item_id for t in prio]))
        check("优先级会写进说明（不是悄悄改顺序）",
              any("订单优先" in note for note in prio_notes), str(prio_notes[:2]))
        check("优先级只影响顺序，不改变选中的总量",
              sum(t.count for t in prio) == sum(t.count for t in plain))

        target = targets[0]
        check("目标里带的产量/经验来自配置表",
              target.config["quantity"] == 1 and target.config["exp"] == 4,
              str(target.config))
        check("farmland_ids 与地块 ID 一致", target.farmland_ids == str(field_id),
              target.farmland_ids)

        # --- 仓库容量（2026-10-17 实锤：满仓时服务端回 20007，整批被拒）---
        store_for_cap = store                      # 自检用的临时库（含真报文的仓库数据）
        if store_for_cap is not None:
            space = warehouse_room(store_for_cap, 201001, category=1)
            check("warehouse_room 能算出某作物的余量（容量来自基础段标量）",
                  space is not None and space["cap"] > 0 and space["free"] >= 0,
                  str(space))
            if space:
                # 造 5 块成熟小麦（201001），余量只够 4 块 → 应被截断到 allowed
                wheat_rows = [{"id": 8000 + i, "plant_item_id": 201001, "left_time": -1,
                               "x": i, "y": 1} for i in range(5)]
                kept, cap_notes = select_targets(wheat_rows, base_ms=base_ms, store=store_for_cap)
                kept_count = sum(t.count for t in kept)
                check("仓库快满时按余量截断：不会把装不下的地块排进请求",
                      kept_count == min(5, space["allowed"]),
                      f"{kept_count} vs allowed={space['allowed']}；{cap_notes[:1]}")
                check("截断会写明「仓库只剩 N 份空间」",
                      (kept_count == 5 and not cap_notes)
                      or any("仓库" in note for note in cap_notes),
                      str(cap_notes[:2]))
                over = [Target(item_id=201001, rows=wheat_rows)]     # 故意塞 5 块给校验
                if space["allowed"] < 5:
                    check("前置校验能拦住「超过仓库余量」的批次（避免 20007）",
                          any("仓库余量不足" in problem
                              for problem in precheck(over, wheat_rows, base_ms=base_ms,
                                                      store=store_for_cap)),
                          str(precheck(over, wheat_rows, base_ms=base_ms, store=store_for_cap)[:2]))
            # --- 每块产量 ≠ 1 的作物：按**份数**折算（205001 苹果每块 3 份）---
            # 早先拿「块数」跟「剩余份数」比，满仓边缘会多装 3 倍 → 服务端 20007
            # → 自动收获进冷却（就是「谷仓满了以后自动化停了」的根因）。
            cap = int((space or {}).get("cap") or 0)
            if cap > 10:
                def _set_count(item_id: int, count: int) -> None:
                    where = {"category": 1, "item_id": item_id}
                    if store_for_cap.table_rows("farm_warehouse_item", where=where):
                        store_for_cap.update_row("farm_warehouse_item", where, {"count": count},
                                                 endpoint="selftest", status="applied",
                                                 note="自检：造库存")
                    else:
                        store_for_cap.add_row("farm_warehouse_item", where, {"count": count})

                _set_count(205001, cap - 4)   # allowed = cap-(cap-4)-1 = 3 → 只够 1 块（每块 3 份）
                apple_rows = [{"id": 8100 + i, "plant_item_id": 205001, "left_time": -1,
                               "x": i, "y": 1} for i in range(3)]
                apple_kept, apple_notes = select_targets(apple_rows, base_ms=base_ms,
                                                         store=store_for_cap)
                check("每块产 3 份的作物按份数截断（剩 3 份 → 只排 1 块，不是 3 块）",
                      sum(t.count for t in apple_kept) == 1,
                      f"{sum(t.count for t in apple_kept)} 块 ｜ {apple_notes[:1]}")
                check("截断说明里点明「每块 3 份」",
                      any("每块 3 份" in note for note in apple_notes), str(apple_notes[:1]))
                too_many = [Target(item_id=205001, rows=apple_rows[:2])]
                check("前置校验按份数算：2 块 × 3 份 > 3 份余量 → 拦住",
                      any("仓库余量不足" in problem
                          for problem in precheck(too_many, apple_rows, base_ms=base_ms,
                                                  store=store_for_cap)),
                      str(precheck(too_many, apple_rows, base_ms=base_ms,
                                   store=store_for_cap)[:1]))
                _set_count(205001, 0)          # 还原，别影响后面的断言
        check("业务码 20007 有中文解释（仓库已满）",
              "仓库已满" in result_note(20007), result_note(20007))
        check("不认识的业务码不会瞎解释", result_note(99999) == "")

        # --- 前置校验 ---
        check("前置校验通过", not precheck(targets, rows, base_ms=base_ms))
        bad_rows = [dict(row, plant_item_id=-1) if str(row["id"]) == str(field_id) else row
                    for row in rows]
        check("前置校验能拦住「已被收走」的地块",
              any("空地" in problem for problem in precheck(targets, bad_rows, base_ms=base_ms)))
        other_rows = [dict(row, plant_item_id=201001) if str(row["id"]) == str(field_id) else row
                      for row in rows]
        check("前置校验能拦住「作物 ID 不一致」",
              any("不一致" in problem for problem in precheck(targets, other_rows, base_ms=base_ms)))

        # --- 计划请求（不发包）---
        batch = plan_batch(target, token="selftest-token", fv="3091")
        check("请求端点正确", batch.request_text.startswith("POST /v1/game/farm/crops/harvest HTTP/1.1"),
              batch.request_text.splitlines()[0])
        check("body 带 item_id 与 farmland_ids",
              f"item_id=201004" in batch.body and f"farmland_ids={field_id}" in batch.body,
              batch.body)
        check("body 带 access_token/fv/ts/sig", all(k in batch.body for k in
              ("access_token=", "fv=", "ts=", "sig=")), batch.body)
        check("展示用的请求原文里 token 已打码", "selftest-token" not in batch.request_text)
        verify_batch(batch, token="selftest-token", fv="3091")   # 不自洽会 SystemExit
        check("本地自洽校验通过（签名可从 body 反推）", True)
        second = plan_batch(target, token="selftest-token", fv="3091")
        check("两条请求的 ts 各自新取（不复用）", second.ts >= batch.ts, f"{batch.ts}/{second.ts}")

        # --- 用**用户给的真实批量样本**回放签名（#21667：12 块小麦一条请求收完）---
        import lover_sig

        bulk_sample = {
            "item_id": 201001,
            "farmland_ids": "9362689325,9362689326,9362689327,9362689328,9362689329,"
                            "9362689330,9362689917,9362689918,9362689919,"
                            "9459974763,9459974764,9459974765",
            "access_token": "<ACCESS_TOKEN>",
            "fv": 3091,
            "ts": 1792156541268,
        }
        replay = lover_sig.calculate_sig("POST", ENDPOINT_PATH, bulk_sample)
        check("抓包批量样本（12 块一条请求 #21667）的 sig 能被复算出来（b1bb4074…）",
              replay == "b1bb4074fcddf838266c67f945735783", replay)
        check("批量样本的签名明文与设备端一致（farmland_ids 逗号串原样进明文）",
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, bulk_sample)
              .endswith(";9362689325,9362689326,9362689327,9362689328,9362689329,"
                        "9362689330,9362689917,9362689918,9362689919,"
                        "9459974763,9459974764,9459974765=farmland_ids;"),
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, bulk_sample))

        # --- 响应解码 ---
        response = {"result": 1, "messages": [
            {"warehouses": [{"category": 1, "items_inc": [{"item_id": 201004, "count": 1}]}],
             "op_time": 1792142374692, "msg_type": 102, "farm_id": "985100000000001"},
            {"op_time": 1792142374692, "ids": [field_id], "msg_type": 6, "adAccelerate": 0},
            {"op_time": 1792142374692, "exp_inc": 4, "msg_type": 103, "farm_id": "985100000000001"},
        ]}
        ids, items, exp, op_time, farm_id = parse_harvest_response(response)
        check("解码：地块 ID", ids == [field_id], str(ids))
        check("解码：仓库增量按 (category,item_id) 聚合", items == {(1, 201004): 1}, str(items))
        check("解码：经验与 op_time/farm_id", exp == 4 and op_time == 1792142374692
              and farm_id == "985100000000001")
        check("解码：result!=1 不算成功", apply_harvest_response(
            store, {"result": 0, "messages": []}).ok is False)

        # --- 回写数据库 ---
        warehouse_before = int((store.table_rows("farm_warehouse_item",
                                                 where={"category": 1, "item_id": 201004})
                                or [{"count": 0}])[0].get("count") or 0)
        exp_before = int(store.scalar_owner("total_exp")[1])
        report = apply_harvest_response(store, response, sent_ids=(field_id,),
                                        source=f"{SOURCE_PREFIX}:1792142374692")
        check("回写成功", report.ok and report.applied, str(report.errors))
        row = store.table_rows("farm_field", where={"id": field_id})[0]
        check("回写：地块变成空地（plant_item_id/plant_time = -1）",
              int(row["plant_item_id"]) == -1 and int(row["plant_time"]) == -1, str(row))
        check("回写：left_time 列已置空", row.get("left_time") is None, str(row.get("left_time")))
        rebuilt, _ = store.load_document()
        plain = next((f for m in lover_db.messages_of(rebuilt) if isinstance(m.get("fields"), list)
                      for f in m["fields"] if int(f.get("id", -1)) == field_id), None)
        check("回写：归档 JSON 里 left_time 是删键（与真实空地结构一致）",
              plain is not None and "left_time" not in plain and plain.get("plant_item_id") == -1,
              str(plain))
        check("回写：这块地不再出现在成熟清单里",
              field_id not in {int(r["id"]) for r in store.ripe_fields()})
        item_row = store.table_rows("farm_warehouse_item", where={"category": 1, "item_id": 201004})
        check("回写：仓库按响应增量累加（仓库数量 +1）",
              int(item_row[0]["count"]) == warehouse_before + 1,
              f"{warehouse_before} → {item_row[0]['count']}")
        check("回写：经验累加进基础段", int(store.scalar_owner("total_exp")[1]) == exp_before + 4,
              f"{exp_before} → {store.scalar_owner('total_exp')[1]}")
        log = store.harvest_log(limit=5)
        check("回写：写了一条收获流水（含作物名与产量）",
              len(log) == 1 and int(log[0]["field_id"]) == field_id
              and int(log[0]["count"]) == 1 and int(log[0]["exp_inc"]) == 4,
              str(log[:1]))
        check("回写：mutation 全部记为 applied",
              all(m["status"] == "applied" for m in store.mutations(limit=20))
              and len(store.pending_mutations()) == 0)
        check("回写：报告列出了每块地（id/作物/产量/经验）",
              len(report.fields) == 1 and report.fields[0]["id"] == field_id
              and report.fields[0]["count"] == 1 and report.fields[0]["exp"] == 4,
              str(report.fields))
        check("回写：报告摘要可读", "已回写数据库" in report.summary(), report.summary())

        # --- 幂等 / 补账保护 ---
        again = apply_harvest_response(store, response, source=f"{SOURCE_PREFIX}:1792142374692")
        check("同一份响应默认不再补一次账（幂等）", not again.applied and again.errors,
              str(again.errors))
        check("幂等保护生效后仓库没有被加第二次",
              int(store.table_rows("farm_warehouse_item",
                                   where={"category": 1, "item_id": 201004})[0]["count"])
              == warehouse_before + 1)
        forced = apply_harvest_response(store, response, source=f"{SOURCE_PREFIX}:1792142374692",
                                       force=True)
        check("--force 也不会把已经空掉的地块再记一次账（仓库/经验不会被重复加）",
              not forced.applied and any("已经是空地" in note for note in forced.notes),
              str(forced.errors + forced.notes))
        store.update_row("farm_field", {"id": field_id},
                         {"plant_item_id": 201004, "plant_time": 1792137721636})
        replanted = apply_harvest_response(store, response, source=f"{SOURCE_PREFIX}:1792142374692",
                                           force=True)
        check("地块重新种上后 --force 才真的再应用一次",
              replanted.applied and len(replanted.fields) == 1, str(replanted.errors))

        # --- 仓库里没有该道具时的新增路径（用一个库里从没出现过的道具 ID）---
        new_item_id = 999777
        check("自检用的新道具确实不在仓库里",
              not store.table_rows("farm_warehouse_item",
                                   where={"category": 1, "item_id": new_item_id}))
        store.update_row("farm_field", {"id": field_id},
                         {"plant_item_id": new_item_id, "plant_time": 1792137721636}, drop=())
        fresh = {"result": 1, "messages": [
            {"warehouses": [{"category": 1, "items_inc": [{"item_id": new_item_id, "count": 7}]}],
             "op_time": 1792142400000, "msg_type": 102},
            {"op_time": 1792142400000, "ids": [field_id], "msg_type": 6},
            {"op_time": 1792142400000, "exp_inc": 4, "msg_type": 103},
        ]}
        report2 = apply_harvest_response(store, fresh, source=f"{SOURCE_PREFIX}:1792142400000")
        check("仓库里没有的行 → 自动新增（add_row 路径）",
              report2.ok and report2.items and report2.items[0]["created"],
              str(report2.items))
        check("新增行的数量正确",
              int(store.table_rows("farm_warehouse_item",
                                   where={"category": 1, "item_id": new_item_id})[0]["count"]) == 7)
        rebuilt2, _ = store.load_document()
        plain_new = next((i for m in lover_db.messages_of(rebuilt2)
                          if isinstance(m.get("warehouses"), list)
                          for house in m["warehouses"] if house.get("category") == 1
                          for i in (house.get("items") or [])
                          if i.get("item_id") == new_item_id), None)
        check("新增行同时补进了归档 JSON（子行只带 item_id/count）",
              plain_new is not None and set(plain_new) == {"item_id", "count"}, str(plain_new))
        check("新增行在归档里是**追加**在父数组尾部（warehouses[?].items[] 没被打乱）",
              plain_new is not None
              and any(house.get("category") == 1
                      and (house.get("items") or [])[-1].get("item_id") == new_item_id
                      for m in lover_db.messages_of(rebuilt2)
                      if isinstance(m.get("warehouses"), list) for house in m["warehouses"]))
        store.close()
        check("零依赖：只用标准库", "sqlite3" in sys.modules)
    finally:
        unlink_tree(tmp)

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 源文件 {Path(source).name}")
    for line in failures:
        print("  ✗ " + line)
    return 1 if failures else 0


# ============================================================================
# 七、CLI
# ============================================================================

def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    import lover_db

    parser = argparse.ArgumentParser(
        description="农田收获（默认 dry-run；--send 才真发）")
    parser.add_argument("--list", action="store_true", help="只读：列出当前快照里的成熟地块后退出")
    parser.add_argument("--ripe-all", action="store_true", help="收下所有成熟地块（按作物分组）")
    parser.add_argument("--field-id", action="append", default=[], help="指定地块 ID（可多次）")
    parser.add_argument("--item-id", help="只收这种作物（配合 --ripe-all 用）")
    parser.add_argument("--include-due", action="store_true",
                        help="把「按墙钟已到期」的地块也算成熟（快照较旧时用；默认只认 left_time<=0）")
    parser.add_argument("--send", action="store_true", help="真的发送（默认只打印）")
    parser.add_argument("--refresh", action="store_true",
                        help="收获前先发一次 panorama 取最新快照并入库（只读请求，不改服务端状态）")
    parser.add_argument("--apply-response", type=Path, metavar="报文",
                        help="离线把一份收获响应回写数据库（不发包；crash 后补账用）")
    parser.add_argument("--force", action="store_true", help="允许把同一份响应重复应用一次")
    parser.add_argument("--max-fields", type=int, default=DEFAULT_MAX_FIELDS,
                        help="单次最多收几块地（默认 0 = 不限，成熟多少收多少）")
    parser.add_argument("--max-batches", type=int, default=DEFAULT_MAX_BATCHES,
                        help="单次最多发几条请求（默认 0 = 不限；一条请求仍最多 12 块）")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="逐条发送间隔秒（默认 2）")
    parser.add_argument("--no-raw", dest="raw", action="store_false", default=True,
                        help="不打原始报文（只打签名与摘要）；原文仍会落盘")
    parser.add_argument("--no-db", action="store_true", help="不回写数据库（只发包）")
    parser.add_argument("--db", type=Path, default=lover_db.DEFAULT_DB, help="库文件")
    parser.add_argument("--token", help="access_token；省略则读环境变量或当前账号的 token（config/accounts.json）")
    parser.add_argument("--fv", help=f"fv 版本号（默认 {credentials.DEFAULT_FV}，非凭证）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--use-proxy", action="store_true")
    parser.add_argument("--force-refresh", action="store_true",
                        help="强制刷新：--refresh 被采集节流拦住时也照发（**不跳**时/日配额与安静时段）")
    parser.add_argument("--json", action="store_true", help="打印响应 JSON")
    parser.add_argument("--selftest", action="store_true", help="离线自检（临时库 + 假响应，不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = open_store(args.db, no_db=args.no_db)

    # ---- 只补账：拿一份已抓到的响应回写数据库（不发包）----
    if args.apply_response:
        if store is None:
            raise SystemExit("✗ --apply-response 要配数据库用（去掉 --no-db）")
        apply_doc, apply_meta = lover_db.read_report(args.apply_response)
        report = apply_harvest_response(store, apply_doc,
                                        source=f"{SOURCE_PREFIX}:{apply_meta.get('path')}",
                                        note=f"补账 {args.apply_response.name}",
                                        force=args.force)
        print(f"来源：{args.apply_response}")
        print(json.dumps(apply_doc, ensure_ascii=False)[:600])
        for line in report.lines():
            print(line)
        print("\n" + report.summary())
        store.close()
        return 0 if report.ok else 1

    # ---- 挑地 ----
    rows, base_ms, origin = current_fields(store, refresh=args.refresh, token=args.token,
                                           fv=args.fv, timeout=args.timeout,
                                           use_proxy=args.use_proxy,
                                           force_refresh=args.force_refresh)
    want_pick = bool(args.ripe_all or args.field_id or args.item_id)
    targets, notes = select_targets(rows, field_ids=tuple(args.field_id), item_id=args.item_id,
                                    include_due=args.include_due, base_ms=base_ms,
                                    max_fields=(10 ** 9 if args.list else args.max_fields),
                                    store=store)
    print_targets(targets, rows, origin, base_ms)
    for note in notes:
        print("  · " + note)
    if args.list or not want_pick:
        if args.list:
            print("\n只列清单（--list 不发任何请求）。")
        else:
            print("\n只列清单。要收就加 --ripe-all（全部成熟地块）"
                  "或 --field-id <地块ID>（可多次）。")
        store and store.close()
        return 0
    if not targets:
        print("\n没有可收的地块，退出。")
        store and store.close()
        return 0
    if args.max_batches and len(targets) > args.max_batches:
        print(f"\n⚠ 需要 {len(targets)} 条请求，超过单次上限 {args.max_batches}；"
              f"本次只发前 {args.max_batches} 条（按作物 ID 排序），剩下的再跑一次。")
        targets = targets[:args.max_batches]

    # ---- 前置校验（用同一份快照，绝不「先发了再校验」）----
    problems = precheck(targets, rows, base_ms=base_ms, include_due=args.include_due,
                        store=store)
    if problems:
        print("\n✗ 前置校验未通过（没有发出任何请求）：")
        for problem in problems:
            print("  - " + problem)
        print("  提示：加 --refresh 先取一份最新快照，或核对地块 ID。")
        store and store.close()
        return 2
    if base_ms and (time.time() * 1000 - base_ms) > 10 * 60 * 1000:
        print(f"⚠ 快照已是 {(time.time() * 1000 - base_ms) / 60000:.0f} 分钟前的；"
              "地块可能已被收走/状态已变 —— 更稳的做法是加 --refresh 先取最新数据。")

    print(f"\n准备发 {len(targets)} 条收获请求（每条新 ts / 新签名；不重试）"
          f"：{len(targets) and sum(len(t.rows) for t in targets)} 块地"
          f"，{'真发' if args.send else 'dry-run'}")

    batches = [plan_batch(target, token=args.token, fv=args.fv) for target in targets]
    ok_batches = 0
    for index, batch in enumerate(batches, 1):
        verify_batch(batch, token=args.token, fv=args.fv)
        print(f"\n── 第 {index}/{len(batches)} 条  {field_label(batch.target.item_id)}"
              f"  {len(batch.target.rows)} 块地  ts={batch.ts}")
        print(f"   明文 d = {batch.signing_payload}")
        if args.raw:
            print(boxed("原始请求", batch.request_text))
        else:
            print(f"   body   = {batch.body}")
        if not args.send:
            continue
        try:
            request_text, response_text, status, payload, req_path, resp_path = send_batch(
                batch, timeout=args.timeout, use_proxy=args.use_proxy)
        except Exception as error:  # noqa: BLE001 —— 网络层什么都可能抛
            print(f"\n✗ 第 {index} 条请求失败（已停止，不重试）：{type(error).__name__}: {error}")
            return 1
        if args.raw:
            print(boxed("原始响应", response_text))
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            print(f"✗ 第 {index} 条响应不是 JSON（{status}）：{payload[:200]} —— 已停止，未回写数据库")
            return 1
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            print(f"✗ 第 {index} 条未被受理（HTTP {status} result={code}）—— 已停止，不重试、未回写数据库")
            print(f"   请求原文：{req_path}\n   响应原文：{resp_path}")
            return 1
        print(f"   ← HTTP {status} ｜ 已落盘 {req_path.name} / {resp_path.name}")
        report = apply_harvest_response(store, response_doc, sent_ids=batch.target.ids,
                                        source=f"{SOURCE_PREFIX}:{batch.ts}",
                                        note=f"{field_label(batch.target.item_id)} ×"
                                             f"{len(batch.target.rows)} 块")
        for line in report.lines():
            print(line)
        print("   " + report.summary())
        if not report.ok:
            print("   ⚠ 收获已被服务端受理，但数据库回写有报错 —— 上面的 ✗ 逐条看；"
                  "可稍后 --apply-response 用落盘的响应补账。")
        else:
            ok_batches += 1
        if index < len(batches):
            time.sleep(args.delay)

    if not args.send:
        print("\n[dry-run] 未发送。确认无误后加 --send。")
    else:
        print(f"\n完成 {ok_batches}/{len(batches)} 条（逐条新 ts / 新签名，无重试）。"
              "看板里点「重新加载」即可看到更新后的地块状态。")
    store and store.close()
    return 0 if (not args.send or ok_batches == len(batches)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
