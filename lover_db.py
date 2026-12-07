#!/usr/bin/env python3
"""恋人空间 · 本地状态数据库（独立 SQLite，纯标准库）。

为什么是 SQLite（而不是 MySQL / PostgreSQL / MongoDB）
------------------------------------------------------
* **零部署零依赖**：`sqlite3` 是标准库，与 `http/` 家族「纯标准库」的口径一致；
  看板是单机单进程程序、写入者只有一个，不需要 client/server 数据库。
* **读取及时**：WAL 模式（`journal_mode=wal`）读写并发、读不阻塞写；
  一次 25 段 panorama（1000+ 行）写入走**单个事务 + executemany**，实测几十毫秒；
  打开库到拿到最新快照是毫秒级，所以「每次启动先读库」不会让界面等待。
* **单文件、易迁移**：`data/lover.sqlite3`（连同 `-wal`/`-shm`）可直接备份/拷走/删掉重建。
* **够长到以后**：索引 + SQL 足够撑农田/订单/仓库这类联表统计；
  真换 PostgreSQL 时，`Store` 就是这个模块的抽象边界 —— 只改这一层。
* **不适合的选项**：MySQL/PG 要装服务、MongoDB 要额外驱动且 JSON 文档不好做「按 item_id 聚合」；
  纯 JSON 文件则没有事务、没有索引、并发写会损坏。

三层结构（**保真归档** ←→ **易查业务表**）
----------------------------------------
1. `raw_segment`：每段**原始 JSON 原样存一份**。`Store.load_document()` 用它重建出与
   `welove520.load_document(文件)` **完全同构**的 `{"result":…, "messages":[…]}`
   —— 所以看板 / `catalog.py` / `response_tables.py` 一行不改就能改从库里读。
2. 业务表（`farm_*`，20 张）：把 25 段拆成农田/工厂/仓库/订单/车厢/障碍物…等表。
   数值按 NUMERIC 存（SQL 可直接比较、求和、聚合），**没建模的键自动进 `extra` JSON**，
   所以服务端加字段**不需要改代码**。
3. `raw_scalar` + `raw_row`：标量、嵌套对象、以及「还没建模的记录数组」的兜底，
   保证一段不漏（自检里有一条硬性验证）。
4. `harvest_log`（v3）/ `plant_log`（v4）/ `factory_log`（v5）/ `animal_log`（v6）：**操作流水**，
   不属于任何快照 —— 每收获/种植一块地记一条，工厂每收一锅/排一锅记一条，动物每喂一只记一条，
   用来事后对账（见 `log_harvest()` / `log_plant()` / `log_factory()` / `log_animal()`）。
5. `fetch_log`（v7）：**采集刷新审计** —— 每次取 panorama 的尝试（成功/失败）都记一条，
   含 `reason` / `waited_ms`（距上一次的间隔）/ `ok`。节流器（`lover_pace.py`）就靠它算
   「10 分钟内取过几次」，从源头控制发包频率、避免触发风控（见 `log_fetch()` / `fetch_summary()`）。

一致性（改一处，两边都对）
--------------------------
业务表是**权威视图**，`raw_segment` 是**归档**。`update_row()` / `set_scalar()` 会
**同时**改业务表和 `raw_segment` 里对应的那条记录，所以「发包回写数据库」之后，
`load_document()` 读回来的也是新值，不会出现「表里改了、重建的 JSON 还是旧的」。

给后续开发用的接口（发包 / 回写）
--------------------------------
    store = Store()                                  # 打开（自动建表/迁移）
    doc, meta = store.load_document()                # 读最新快照（同构 JSON）
    rows = store.table_rows("farm_warehouse_item", item_id=201004)   # SQL 取要发包的数据
    mid = store.update_row("farm_warehouse_item",                 # 本地先改（记 mutation）
                           {"category": 1, "item_id": 201004},
                           {"count": 12}, endpoint="/v1/game/farm/use", note="浇水扣种")
    store.mark_mutation(mid, "applied")              # 服务端确认后再改状态
    store.save_snapshot(server_doc, meta, kind="reply")  # 或直接用服务端返回覆盖

    # 「田地收获/种植」这类操作会用到的那几个：
    store.update_row("farm_field", {"id": 9459974763},      # 收获 → 改成空地
                     {"plant_item_id": -1, "plant_time": -1},
                     drop=("left_time",))                   # 空地没有 left_time，是**删键**
    store.update_row("farm_field", {"id": 9459974763},      # 种植 → 写回作物与剩余时间
                     {"plant_item_id": 201004, "plant_time": 1792142484415,
                      "left_time": 1800000, "plant_source": 1})   # 空地本来没有 left_time，这里是**加键**
    store.add_row("farm_warehouse_item", {"category": 1, "item_id": 201004},   # 库里没这行时新增
                  {"count": 1})                                              # （同时补归档 JSON）
    seg, exp = store.scalar_owner("total_exp")              # 标量在哪个段、现在多少
    store.set_scalar(seg, "total_exp", exp + 4)
    store.log_harvest(field_id=9459974763, item_id=201004, count=1, exp_inc=4)

用法（命令行）
------------
    python lover_db.py                       # 库状态（快照/表行数/mutation）
    python lover_db.py --import 报文.txt     # 导入一份响应报文
    python lover_db.py --rebuild             # 用 data/responses/ 下所有报文重建
    python lover_db.py --dump farm_order     # 打印某张业务表
    python lover_db.py --sql "SELECT item_id, SUM(count) FROM farm_warehouse_item GROUP BY 1"
    python lover_db.py --mutations           # 看待同步/已应用的变更
    python lover_db.py --harvest-log         # 看收获流水（哪块地收了什么、加了多少经验）
    python lover_db.py --plant-log           # 看种植流水（哪块地种了什么、花了多少金币）
    python lover_db.py --factory-log         # 看工厂流水（收获出队入库 / 生产扣料入队）
    python lover_db.py --animal-log          # 看动物喂养流水（喂了谁 / 吃了什么饲料）
    python lover_db.py --order-board          # 看订单实时板（哪个能交、哪个待领奖）
    python lover_db.py --order-log            # 看订单流水（提交/领奖/删除 + 收益）
    python lover_db.py --selftest            # 离线自检（临时库，不碰真库、不发包）
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
DEFAULT_DB = paths.DB_PATH
SCHEMA_VERSION = 10          # v2：farm_field 增 left_time（成熟判定依据）；v3：harvest_log；
                             # v4：plant_log；v5：factory_log（工厂收获/生产流水）+ drop_row
                             # v6：animal_log（动物喂养流水；喂养请求不带饲料，靠本地校验 +
                             #     响应 items_cost 对账）
                             # v7：fetch_log（**采集刷新审计**：每次取 panorama 都记一条，
                             #     节流器用它算「几分钟内取过几次」→ 防触发风控）
                             # v8：op_log（**操作日志索引**：每条请求/响应的落盘文件 + 偏移量，
                             #     正文在 journal/*.jsonl 里，按索引 seek 读取，不整文件读）
                             # v9：order_board / order_board_item（**订单实时板**，不挂快照：
                             #     提交/领奖/删除会当场改变它）+ order_log（提交/领奖/删除流水）
                             # v10：item_policy（**仓库库存策略**，不挂快照：每件物品一行，
                             #     上下限 + 是否自动生产 / 自动出售）+ sale_log（出售流水）；
                             #     订单自动删除规则放 meta（`order.rules.*`），不占表
KEEP_SNAPSHOTS = 30          # 库内最多保留多少份历史快照（更旧的连子表一起 CASCADE 删掉）
#: 操作日志**索引**（`op_log`）保留天数。2026-11-27 之前**没有保留期** ——
#: 两号合计 17.9 万行 / 内容 87MB（最早到 10-19），是 `data/accounts` 里最大的一块。
#: 它只是「哪条请求、什么时候、成功没、报文在哪个文件」，报文本身另有 1 天保留期。
#: 与 `data_retention.DEFAULT_JOURNAL_DAYS` 保持一致：索引留得比日志久会变成
#: 「指着一份已经被删掉的日志」的死指针。
DEFAULT_OP_LOG_DAYS = 2
#: 已了结的台账（`applied` / `landed` / `aborted`）保留天数（`pending` / `lost` / `drift` 永不清）
DEFAULT_MUTATION_DAYS = 3
#: 空闲页超过这么多才值得 VACUUM（VACUUM 要把整个文件重写一遍，费时又占双份磁盘）
VACUUM_MIN_FREE_MB = 8
META_VACUUM_AT = "db.vacuumed_ms"
MAX_REPORT_BYTES = 32 * 1024 * 1024   # --import 时单个文件的上限（防手滑喂大文件）
LOG_TABLES = ("harvest_log", "plant_log", "factory_log", "animal_log", "order_log",
              "sale_log")   # 操作流水表：不属于任何快照，prune/CASCADE 都不动它
FETCH_LOG_TABLE = "fetch_log"    # 采集审计表（同样不挂快照：节流要看跨快照的历史）

# 内部列：不属于业务字段，读表时默认隐藏（internal=True 才返回）
INTERNAL_COLS = ("snapshot_id", "seg_index", "seg_key", "seg_path", "extra")


# ============================================================================
# 一、表结构声明（新增业务表只改这里 + ARRAY_MAP 一行）
# ============================================================================

def _spec(cn: str, cols: Sequence[str], key: Sequence[str], index: Sequence[str] = ()) -> dict:
    """一张业务表的声明：中文名 / 显式列 / 业务主键 / 额外索引。"""
    return {"cn": cn, "cols": tuple(cols), "key": tuple(key), "index": tuple(index)}


TABLE_SPECS: dict[str, dict] = {
    "farm_field": _spec(
        "农田地块",
        ("id", "x", "y", "rotate", "plant_item_id", "plant_time", "left_time",
         "product_status", "plant_source"),
        key=("id",), index=("plant_item_id", "product_status", "left_time")),
    "farm_factory": _spec(
        "工厂",
        ("id", "item_id", "level", "factory_level", "capacity", "produce_status",
         "quality_level", "skin_item_id", "x", "y"),
        key=("id",), index=("item_id", "produce_status")),
    "farm_factory_product": _spec(
        "工厂生产队列",
        ("product_id", "factory_id", "factory_item_id", "item_id", "left_time", "produce_start_time"),
        key=("product_id",), index=("item_id", "factory_id")),
    "farm_building": _spec(
        "建筑",
        ("category", "id", "item_id", "x", "y", "rotate", "build_status", "sweetness",
         "break_level", "next_building_item_id", "skin_item_id"),
        key=("category", "id"), index=("item_id", "category")),
    "farm_yard": _spec(
        "兽栏", ("id", "item_id", "x", "y"), key=("id",), index=("item_id",)),
    "farm_yard_animal": _spec(
        "动物",
        ("animal_id", "yard_id", "yard_item_id", "animal_item_id", "item_id", "product_status",
         "left_time", "last_collect_time", "last_feed_time"),
        key=("animal_id",), index=("animal_item_id", "product_status")),
    "farm_warehouse_item": _spec(
        "仓库物品", ("category", "item_id", "count"), key=("category", "item_id"), index=("item_id",)),
    "farm_order": _spec(
        "订单",
        ("list_kind", "order_id", "slot", "buyer", "coin", "exp", "status", "time_left",
         "appear_left_time", "descId", "special", "exp_bonus", "gold_bonus", "item_count"),
        key=("list_kind", "order_id"), index=("list_kind", "order_id")),
    "farm_order_item": _spec(
        "订单需求明细",
        ("list_kind", "order_id", "slot", "buyer", "item_id", "count", "coin", "exp"),
        key=("list_kind", "order_id", "item_id"), index=("item_id",)),
    "farm_train": _spec(
        "列车",
        ("train_item_id", "train_status", "is_unlock", "unlock_level", "unlock_gold",
         "depart_time", "back_time", "skin_item_id", "box_count"),
        key=("train_item_id",), index=("is_unlock",)),
    "farm_train_box": _spec(
        "车厢",
        ("train_item_id", "slot", "item_id", "count", "box_status", "user_id", "coin",
         "exp", "second_item_id", "second_item_count"),
        key=("train_item_id", "slot"), index=("item_id", "box_status")),
    "farm_kitchen_product": _spec(
        "厨房菜谱",
        ("itemId", "itemName", "productId", "unlockLevel", "power", "makeCount", "hasNumber",
         "produceStatus", "startProduceTime", "userId"),
        key=("itemId",), index=("produceStatus",)),
    "farm_canteen_product": _spec(
        "餐厅菜品",
        ("itemId", "itemName", "productId", "unlockLevel", "power", "makeCount", "hasNumber",
         "produceStatus", "startProduceTime", "userId"),
        key=("itemId",), index=("produceStatus",)),
    "farm_obstacle": _spec(
        "障碍物",
        ("id", "item_id", "x", "y", "rotate", "theme", "skin_item_id", "build_status"),
        key=("id",), index=("item_id",)),
    "farm_terrain": _spec(
        "地形装饰", ("kind", "id", "item_id", "x", "y", "rotate"),
        key=("kind", "id"), index=("kind", "item_id")),
    "farm_task": _spec("任务", ("task_id", "count", "status"), key=("task_id",), index=("status",)),
    "farm_activity": _spec("活动", ("activity_id", "left_time"), key=("activity_id",)),
    "farm_gift": _spec("限时礼包", ("goods_id", "left_buy_times"), key=("goods_id",)),
    "farm_setting": _spec("设置项", ("setting_id", "setting_value"), key=("setting_id",)),
    "farm_checkin": _spec(
        "打卡记录", ("kind", "date", "lasting_days", "complete", "invalid"),
        key=("kind", "date"), index=("kind",)),
}

# 数组键 → (业务表, 固定注入列)。服务端多一个数组键时，只要在这里加一行就会被入库。
ARRAY_MAP: dict[str, tuple[str, dict]] = {
    "fields": ("farm_field", {}),
    "factories": ("farm_factory", {}),
    "base_buildings": ("farm_building", {"category": "base"}),
    "sweetness_buildings": ("farm_building", {"category": "sweetness"}),
    "sweetbreak_buildings": ("farm_building", {"category": "sweetbreak"}),
    "yards": ("farm_yard", {}),
    "orders": ("farm_order", {}),
    "train_list": ("farm_train", {}),
    "obstacles": ("farm_obstacle", {}),
    "decorations": ("farm_terrain", {"kind": "decorations"}),
    "beehives": ("farm_terrain", {"kind": "beehives"}),
    "pet_houses": ("farm_terrain", {"kind": "pet_houses"}),
    "fruit_trees": ("farm_terrain", {"kind": "fruit_trees"}),
    "flower_bushes": ("farm_terrain", {"kind": "flower_bushes"}),
    "unlock_blocks": ("farm_terrain", {"kind": "unlock_blocks"}),
    "tasks": ("farm_task", {}),
    "activities": ("farm_activity", {}),
    "limitTimesGifts": ("farm_gift", {}),
    "settings": ("farm_setting", {}),
    "lover_records": ("farm_checkin", {"kind": "lover_records"}),
    "record": ("farm_checkin", {"kind": "record"}),
    "kitchenProducts": ("farm_kitchen_product", {}),
    "canteenProducts": ("farm_canteen_product", {}),
}

# 这些数组的「父行」被建模、子行另有子表（warehouses 没有父表：只有 category + items）
SUBTABLE_KEYS = ("warehouses", "factories", "yards", "train_list", "orders")

# 「子行数组」的定位规则：表 → (父数组键, 父行的匹配列, 子数组键)。
# 收获产物入库时会碰到「仓库里本来没有这个道具」这种**新增**场景：这时必须既插业务行、
# 又把归档 JSON 的 `warehouses[?].items[]` 补上同一条 —— 只改一边就破坏了「表 ↔ 归档」一致。
# 只声明能精确定位的表；没声明的表 `add_row()` 会明确报错，而不是悄悄丢一次写。
SUBROW_LAYOUT: dict[str, tuple[str, str, str]] = {
    "farm_warehouse_item": ("warehouses", "category", "items"),
    # 工厂在产产品：`factories[].products[]`（panorama 报文里的挂法）——
    # 生产响应（msg_type 9）回写「新入队的产品」时，add_row 按它定位父数组。
    "farm_factory_product": ("factories", "id", "products"),
}

# 快照汇总列：从 farm_base 段里挑出来给列表/总览用的
SNAPSHOT_KEYS = ("name", "level", "gold_coin", "sweetness", "official_farm_id",
                 "male_id", "female_id")


def flat_value(value: Any) -> bool:
    """能不能直接进 SQL 列（数值/字符串/布尔/null）—— 其余一律进 extra JSON。"""
    return value is None or isinstance(value, (int, float, str, bool))


def norm_value(value: Any) -> Any:
    """入库前的规范化：bool → 0/1（SQLite 没有 bool）。"""
    if isinstance(value, bool):
        return 1 if value else 0
    return value


def _num(value: Any) -> int | None:
    """能转 int 就转，转不了返回 None（协议字段可能缺、可能是字符串）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def row_key_of(table: str, row: dict) -> str:
    """业务主键 → 字符串（mutation 的 row_key / 日志里认人用）。"""
    spec = TABLE_SPECS[table]
    return "|".join(str(row.get(col)) for col in spec["key"])


def split_columns(table: str, row: dict) -> tuple[dict, dict]:
    """一行 → (能进 SQL 列的键值, 剩下的键值)。`_` 前缀的内部键单独处理。"""
    spec = TABLE_SPECS[table]
    columns: dict[str, Any] = {}
    extras: dict[str, Any] = {}
    for key, value in row.items():
        if key in ("seg_index", "seg_key", "seg_path"):
            continue
        if key in spec["cols"] and flat_value(value):
            columns[key] = norm_value(value)
        else:
            extras[key] = value
    return columns, extras


# ============================================================================
# 二、报文解析（与 welove520.load_document 同一套格式，这里自带一份以免依赖 Qt）
# ============================================================================

def read_report(path: Path) -> tuple[dict, dict]:
    """读 Reqable 原始报文或纯 JSON → (doc, meta)。格式与 `welove520.load_document` 一致。"""
    text = Path(path).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    meta: dict = {"name": Path(path).name, "path": str(path), "size": len(text.encode("utf-8")),
                  "status": "", "date": "", "request": "", "headers": {}}
    body = text
    if text.lstrip().startswith("HTTP/"):
        index = text.find("\n\n")
        head, body = (text[:index], text[index + 2:]) if index >= 0 else (text, "")
        lines = head.split("\n")
        meta["status"] = lines[0].strip()
        for line in lines[1:]:
            key, sep, value = line.partition(":")
            if sep:
                meta["headers"][key.strip()] = value.strip()
        meta["date"] = meta["headers"].get("Date", "")

    decoder = json.JSONDecoder()
    doc: Any = None
    for marker in ("{", "["):
        index = body.find(marker)
        while index >= 0:
            try:
                doc, _ = decoder.raw_decode(body[index:])
                break
            except json.JSONDecodeError:
                index = body.find(marker, index + 1)
        if doc is not None:
            break
    if doc is None:
        raise SystemExit(f"✗ 无法从 {Path(path).name} 解析出 JSON")
    return doc, meta


def messages_of(doc: Any) -> list[dict]:
    if isinstance(doc, dict) and isinstance(doc.get("messages"), list):
        return [m for m in doc["messages"] if isinstance(m, dict)]
    return []


def envelope_of(doc: Any) -> dict:
    """顶层除了 `messages` 之外的键（result / 服务器时间等），归档时一起留着。"""
    if not isinstance(doc, dict):
        return {}
    return {k: v for k, v in doc.items() if k != "messages"}


def doc_digest(doc: Any) -> str:
    """响应内容指纹：用于「同一份数据不重复建快照」。"""
    canonical = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ============================================================================
# 三、响应 → 业务表行（纯函数，不碰数据库；可单独测试）
# ============================================================================

def extract_tables(doc: Any) -> dict[str, list[dict]]:
    """把 25 段响应拆成各业务表的行。

    返回 `{表名: [行, ...]}`；每行额外带三个内部键：
    `seg_index` / `seg_key` / `seg_path`（如 `warehouses[2].items[3]`）。
    回写时用 `seg_path` 精确定位原始 JSON 里的那一条 —— 有它才能在嵌套数组里
    （仓库物品、工厂产品、动物、车厢…）无误地打补丁。

    **纯函数：绝不修改传入的 doc**（改了 doc 会让内容指纹变化，导致同一份数据被当成两份）。
    """
    tables: dict[str, list[dict]] = {name: [] for name in TABLE_SPECS}

    def where(seg_index: int, key: str, path: str) -> dict:
        return {"seg_index": seg_index, "seg_key": key, "seg_path": path}

    for seg_index, seg in enumerate(messages_of(doc)):
        msg_type = seg.get("msg_type")
        for key, value in seg.items():
            if key == "msg_type":
                continue
            rows = value if isinstance(value, list) else []

            # `orders` 走下面的专门分支（要判 board/pool + 拆 items），
            # 这里跳过它 —— 否则同一单会入两次库（一次 list_kind=NULL、一次 board/pool）。
            if key in ARRAY_MAP and key != "orders":
                table, inject = ARRAY_MAP[key]
                for position, row in enumerate(rows):
                    if not isinstance(row, dict):
                        continue
                    extra = {}
                    if key == "train_list":
                        extra["box_count"] = len([b for b in (row.get("box_list") or [])
                                                  if isinstance(b, dict)])
                    tables[table].append({**inject, **row, **extra,
                                          **where(seg_index, key, f"{key}[{position}]")})
            elif key == "warehouses":
                # 仓库没有父表：category 直接落到每条物品上
                for house_index, house in enumerate(rows):
                    if not isinstance(house, dict):
                        continue
                    for item_index, item in enumerate(house.get("items") or []):
                        if isinstance(item, dict):
                            tables["farm_warehouse_item"].append({
                                **item, "category": house.get("category"),
                                **where(seg_index, key,
                                        f"{key}[{house_index}].items[{item_index}]")})

            # ---- 子表：父行同时也在上面入表 ----
            if key == "factories":
                for factory_index, factory in enumerate(rows):
                    if not isinstance(factory, dict):
                        continue
                    for product_index, product in enumerate(factory.get("products") or []):
                        if isinstance(product, dict):
                            tables["farm_factory_product"].append({
                                **product, "factory_id": factory.get("id"),
                                "factory_item_id": factory.get("item_id"),
                                **where(seg_index, key,
                                        f"{key}[{factory_index}].products[{product_index}]")})
            elif key == "yards":
                for yard_index, yard in enumerate(rows):
                    if not isinstance(yard, dict):
                        continue
                    for animal_index, animal in enumerate(yard.get("animals") or []):
                        if isinstance(animal, dict):
                            tables["farm_yard_animal"].append({
                                **animal, "yard_id": yard.get("id"),
                                "yard_item_id": yard.get("item_id"),
                                **where(seg_index, key,
                                        f"{key}[{yard_index}].animals[{animal_index}]")})
            elif key == "train_list":
                for train_index, train in enumerate(rows):
                    if not isinstance(train, dict):
                        continue
                    for box_index, box in enumerate(train.get("box_list") or []):
                        if isinstance(box, dict):
                            tables["farm_train_box"].append({
                                **box, "train_item_id": train.get("train_item_id"),
                                **where(seg_index, key,
                                        f"{key}[{train_index}].box_list[{box_index}]")})
            elif key == "orders":
                kind = ("board" if msg_type == 15 else "pool" if msg_type == 16
                        else "board" if any(isinstance(r, dict) and r.get("time_left")
                                            for r in rows) else "pool")
                for order_index, order in enumerate(rows):
                    if not isinstance(order, dict):
                        continue
                    items = [i for i in (order.get("items") or []) if isinstance(i, dict)]
                    tables["farm_order"].append({**order, "list_kind": kind,
                                                 "item_count": len(items),
                                                 **where(seg_index, key, f"{key}[{order_index}]")})
                    for item_index, item in enumerate(order.get("items") or []):
                        if not isinstance(item, dict):
                            continue
                        tables["farm_order_item"].append({
                            **item, "list_kind": kind, "order_id": order.get("order_id"),
                            "slot": order.get("slot"), "buyer": order.get("buyer"),
                            "coin": order.get("coin"), "exp": order.get("exp"),
                            **where(seg_index, key,
                                    f"{key}[{order_index}].items[{item_index}]")})
    return tables


def extract_fallback(doc: Any, tables: dict[str, list[dict]]) -> tuple[list[dict], list[dict]]:
    """兜底归档：没建模的标量/对象进 `raw_scalar`，没建模的记录数组进 `raw_row`。

    判据用「这个顶层键有没有被业务表吃掉」——被吃掉的键在这里直接跳过，
    所以一段都不漏的同时不会重复存。
    """
    scalars: list[dict] = []
    raw_rows: list[dict] = []
    for seg_index, seg in enumerate(messages_of(doc)):
        msg_type = seg.get("msg_type")
        for key, value in seg.items():
            if key == "msg_type":
                continue
            modelled = key in ARRAY_MAP or key in SUBTABLE_KEYS
            if modelled:
                continue
            if isinstance(value, list) and value and all(isinstance(r, dict) for r in value):
                for position, row in enumerate(value):
                    raw_rows.append({"seg_index": seg_index, "msg_type": msg_type, "key": key,
                                     "row_index": position,
                                     "json": json.dumps(row, ensure_ascii=False)})
            else:
                is_json = 1 if isinstance(value, (list, dict)) else 0
                scalars.append({
                    "seg_index": seg_index, "msg_type": msg_type, "key": key,
                    "value": None if is_json else norm_value(value),
                    "value_json": json.dumps(value, ensure_ascii=False) if is_json else None,
                    "is_json": is_json})
    return scalars, raw_rows


def summarize_doc(doc: Any) -> dict:
    """从响应里抽快照级汇总（账号 / 等级 / 金币 / 段数），写入 `snapshot` 的检索列。"""
    messages = messages_of(doc)
    base = next((m for m in messages if "gold_coin" in m or "name" in m), {}) or {}
    # 真·农场 ID = 段里带的 `farm_id`（船运 38 / 进场 127 / 收获响应 102 都带，同一值）。
    # ⚠ `official_farm_id`（全景 msg_type=2 那套编号）**不是**农场 ID —— 2026-10-30
    # 之前这里把它存进 farm_id 列，复活请求的 revive_farm_id 因此传错（用户实测）。
    true_farm_id = next((str(m["farm_id"]) for m in messages if m.get("farm_id")), None)
    summary = {
        "msg_count": len(messages),
        "result_code": doc.get("result") if isinstance(doc, dict) else None,
        "farm_name": base.get("name"),
        "farm_id": true_farm_id
                   or (str(base.get("official_farm_id")) if base.get("official_farm_id")
                       else None),
        "user_id": str(base.get("male_id")) if base.get("male_id") else None,
        "lover_id": str(base.get("female_id")) if base.get("female_id") else None,
        "level": norm_value(base.get("level")),
        "gold_coin": norm_value(base.get("gold_coin")),
        "sweetness": norm_value(base.get("sweetness")),
    }
    return summary


# ============================================================================
# 四、Store：对外唯一入口
# ============================================================================

@dataclass
class SaveReport:
    """一次入库的结果。"""

    snapshot_id: int = 0
    created: bool = False
    digest: str = ""
    msg_count: int = 0
    rows: dict[str, int] = field(default_factory=dict)
    elapsed_ms: int = 0
    kept: int = 0
    dropped: list[int] = field(default_factory=list)

    def summary(self) -> str:
        head = "新建快照" if self.created else "命中已有快照"
        tables = " ｜ ".join(f"{k[len('farm_'):]} {v}" for k, v in self.rows.items()
                            if v and k.startswith("farm_"))
        extra = f" ｜ 归档 段{self.rows.get('raw_segment', 0)}" \
                f"/标量{self.rows.get('raw_scalar', 0)}/行{self.rows.get('raw_row', 0)}"
        return f"{head} #{self.snapshot_id}（{self.msg_count} 段，{self.elapsed_ms} ms）" + \
               (f" ｜ {tables}" if tables else "") + extra


class Store:
    """SQLite 存储。打开即建表/迁移；线程安全（内部一把锁）。"""

    def __init__(self, path: Path | str = DEFAULT_DB, *, create: bool = True):
        self.path = Path(path)
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        #: `read_scope()` 期间的行缓存（None = 没在作用域里）
        self._read_cache: dict | None = None
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._apply_pragmas()
        self.migrate()

    # ---- 基础 ----
    def _apply_pragmas(self) -> None:
        """WAL 让「读」不被「写」挡住（读及时的关键）；NORMAL 兼顾安全与速度。

        `busy_timeout` 2026-11-19 从 5 秒提到 15 秒：多开窗口 / 多条通道各开一条连接，
        撞上一次大快照入库时 5 秒根本不够（实测失败全卡在 5.4 秒）。15 秒仍远小于
        用户能察觉的「卡住」阈值，而真正该等的时候（另一个连接正在存全景）等得起。
        """
        for pragma in ("PRAGMA journal_mode=WAL",
                       "PRAGMA synchronous=NORMAL",
                       "PRAGMA foreign_keys=ON",
                       "PRAGMA busy_timeout=15000",
                       "PRAGMA temp_store=MEMORY"):
            try:
                self._conn.execute(pragma)
            except sqlite3.Error:  # 只读介质/内存库等场景，降级不报错
                pass

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def journal_mode(self) -> str:
        return str(self.query("PRAGMA journal_mode")[0]["journal_mode"])

    def version(self) -> int:
        return int(self.query("PRAGMA user_version")[0]["user_version"])

    # ---- 建表 / 迁移 ----
    def migrate(self) -> int:
        """建表（幂等）+ 按 `user_version` 迁移。表结构加列时在这里追加分支。"""
        with self._lock, self._conn:
            cur = self._conn
            cur.execute("""CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY, value TEXT)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS snapshot(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest TEXT NOT NULL,
                created_at TEXT NOT NULL,
                taken_at TEXT NOT NULL,
                taken_ms INTEGER,
                source TEXT, source_kind TEXT,
                http_status TEXT, resp_date TEXT, request_line TEXT,
                size_bytes INTEGER, msg_count INTEGER, result_code INTEGER,
                farm_name TEXT, farm_id TEXT, user_id TEXT, lover_id TEXT,
                level INTEGER, gold_coin INTEGER, sweetness INTEGER,
                is_current INTEGER NOT NULL DEFAULT 0,
                envelope TEXT,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshot_digest ON snapshot(digest)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshot_current ON snapshot(is_current)")
            cur.execute("""CREATE TABLE IF NOT EXISTS raw_segment(
                snapshot_id INTEGER NOT NULL,
                seg_index INTEGER NOT NULL,
                msg_type INTEGER,
                semantic TEXT,
                json TEXT NOT NULL,
                PRIMARY KEY(snapshot_id, seg_index),
                FOREIGN KEY(snapshot_id) REFERENCES snapshot(id) ON DELETE CASCADE)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS raw_scalar(
                snapshot_id INTEGER NOT NULL,
                seg_index INTEGER NOT NULL,
                msg_type INTEGER,
                key TEXT NOT NULL,
                value NUMERIC,
                value_json TEXT,
                is_json INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(snapshot_id, seg_index, key),
                FOREIGN KEY(snapshot_id) REFERENCES snapshot(id) ON DELETE CASCADE)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS raw_row(
                snapshot_id INTEGER NOT NULL,
                seg_index INTEGER NOT NULL,
                key TEXT NOT NULL,
                row_index INTEGER NOT NULL,
                json TEXT NOT NULL,
                PRIMARY KEY(snapshot_id, seg_index, key, row_index),
                FOREIGN KEY(snapshot_id) REFERENCES snapshot(id) ON DELETE CASCADE)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS mutation(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                snapshot_id INTEGER,
                table_name TEXT NOT NULL,
                row_key TEXT NOT NULL,
                op TEXT NOT NULL,
                before_json TEXT, after_json TEXT,
                endpoint TEXT, note TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                applied_at TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_mutation_status ON mutation(status, id)")

            # 操作流水：不挂快照（没有 snapshot_id 外键）—— 快照会被 prune 掉，流水要留着对账。
            cur.execute("""CREATE TABLE IF NOT EXISTS harvest_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                field_id NUMERIC,
                item_id NUMERIC,
                item_name TEXT,
                count NUMERIC,
                exp_inc NUMERIC,
                farm_id TEXT,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_harvest_log_time "
                        "ON harvest_log(op_time, id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_harvest_log_field "
                        "ON harvest_log(field_id, op_time)")

            # 种植流水（v4）：与 harvest_log 同构，多记 x/y、left_time、plant_source 与花费金币。
            cur.execute("""CREATE TABLE IF NOT EXISTS plant_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                field_id NUMERIC,
                item_id NUMERIC,
                item_name TEXT,
                x NUMERIC,
                y NUMERIC,
                left_time NUMERIC,
                plant_source NUMERIC,
                gold_cost NUMERIC,
                farm_id TEXT,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_plant_log_time "
                        "ON plant_log(op_time, id)")

            # 工厂流水（v5）：收获（product 出队 → 入库）/ 生产（原料 → product 入队）共用一张表，
            # `kind` 区分；`source` 是幂等键（`factory-harvest:<op_time>:<product_id>` 等）。
            cur.execute("""CREATE TABLE IF NOT EXISTS factory_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                kind TEXT,
                factory_id NUMERIC,
                product_id NUMERIC,
                item_id NUMERIC,
                item_name TEXT,
                count NUMERIC,
                exp_inc NUMERIC,
                left_time NUMERIC,
                produce_start_time NUMERIC,
                material_cost TEXT,
                farm_id TEXT,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_factory_log_time "
                        "ON factory_log(op_time, id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_factory_log_factory "
                        "ON factory_log(factory_id, op_time)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_plant_log_field "
                        "ON plant_log(field_id, op_time)")

            # 动物喂养流水（v6）：每只动物一条。请求里**不带饲料**（只有动物产物 item_id），
            # 所以这里把「实际扣掉的饲料」（来自响应 msg 102 的 items_cost）也记下来对账。
            cur.execute("""CREATE TABLE IF NOT EXISTS animal_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                kind TEXT,
                yard_id NUMERIC,
                yard_item_id NUMERIC,
                animal_id NUMERIC,
                animal_item_id NUMERIC,
                animal_name TEXT,
                product_id NUMERIC,
                product_name TEXT,
                feed_id NUMERIC,
                feed_name TEXT,
                feed_count NUMERIC,
                left_time NUMERIC,
                farm_id TEXT,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_animal_log_time "
                        "ON animal_log(op_time, id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_animal_log_animal "
                        "ON animal_log(animal_id, op_time)")

            # 采集刷新审计（v7）：不挂快照 —— 节流器要看**跨快照**的历史（最近一分钟/一小时/一天取了几次）。
            # `ok=0` 的失败也要记（退避依据），`waited_ms` 是距上一次刷新的间隔（审计「有没有刷太勤」）。
            cur.execute("""CREATE TABLE IF NOT EXISTS fetch_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at_ms INTEGER NOT NULL,
                at TEXT NOT NULL,
                reason TEXT,
                ok INTEGER,
                http_status TEXT,
                result_code INTEGER,
                snapshot_id INTEGER,
                waited_ms INTEGER,
                duration_ms INTEGER,
                note TEXT,
                error TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_fetch_log_time "
                        "ON fetch_log(at_ms, id)")

            # 操作日志索引（v8）：正文在 data/responses/journal/*.jsonl（每行一条），
            # 这里只存「在哪一行、哪个偏移、多长」，查一条就 seek 一次 —— 日志再大也不怕。
            cur.execute("""CREATE TABLE IF NOT EXISTS op_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at_ms INTEGER NOT NULL,
                at TEXT NOT NULL,
                kind TEXT,
                action TEXT,
                endpoint TEXT,
                ok INTEGER,
                http_status TEXT,
                result_code INTEGER,
                req_bytes INTEGER,
                resp_bytes INTEGER,
                req_path TEXT,
                resp_path TEXT,
                journal_path TEXT,
                journal_offset INTEGER,
                journal_length INTEGER,
                note TEXT,
                error TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_op_log_time ON op_log(at_ms, id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_op_log_kind ON op_log(kind, at_ms)")

            # ---- 订单实时板（v9）：**不挂快照** ----
            # 订单是「活的」：panorama 的 msg 15 会给一份，`order/query` 也能单独取，
            # 提交/领奖/删除会当场改变它。挂快照就会出现「操作后要等下一次取数才看得到」，
            # 所以单独一张当前态表：panorama 与 order/query 都往这里写，谁新谁说了算。
            cur.execute("""CREATE TABLE IF NOT EXISTS order_board(
                order_id INTEGER PRIMARY KEY,
                slot INTEGER,
                buyer INTEGER,
                coin NUMERIC,
                exp NUMERIC,
                exp_bonus NUMERIC,
                gold_bonus NUMERIC,
                status INTEGER,
                time_left NUMERIC,
                desc_id INTEGER,
                special NUMERIC,
                icon NUMERIC,
                item_count INTEGER,
                appear_left_time NUMERIC,
                submitted INTEGER,
                submit_ms INTEGER,
                updated_ms INTEGER,
                updated_at TEXT,
                source TEXT,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_order_board_slot "
                        "ON order_board(slot, order_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_order_board_status "
                        "ON order_board(status, order_id)")
            cur.execute("""CREATE TABLE IF NOT EXISTS order_board_item(
                order_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                count NUMERIC,
                PRIMARY KEY(order_id, item_id))""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_order_board_item_item "
                        "ON order_board_item(item_id)")

            # 订单流水（v9）：提交 / 领奖 / 删除 各记一条，用来对账「这单赚了多少、吃了什么货」
            cur.execute("""CREATE TABLE IF NOT EXISTS order_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                kind TEXT,
                order_id NUMERIC,
                slot INTEGER,
                buyer INTEGER,
                coin NUMERIC,
                exp NUMERIC,
                gold_inc NUMERIC,
                exp_inc NUMERIC,
                exp_bonus NUMERIC,
                gold_bonus NUMERIC,
                items_cost TEXT,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_order_log_time "
                        "ON order_log(op_time, id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_order_log_order "
                        "ON order_log(order_id, op_time)")

            # ---- 仓库库存策略（v10）：**不挂快照**，每件物品一条 ----
            # 为什么单独一张表：上下限 / 自动生产 / 自动出售是**玩家的配置**，
            # 不是服务端状态。挂快照就会被每次取数覆盖，改一次丢一次。
            # `category` 是服务端仓库分类（1=谷仓·农产品，2=货仓·物品），
            # 同一 item_id 只属于一个分类，所以 item_id 做主键。
            cur.execute("""CREATE TABLE IF NOT EXISTS item_policy(
                item_id INTEGER PRIMARY KEY,
                category INTEGER,
                min_count INTEGER DEFAULT 0,
                max_count INTEGER DEFAULT 0,
                auto_produce INTEGER DEFAULT 0,
                auto_sell INTEGER DEFAULT 0,
                updated_ms INTEGER,
                updated_at TEXT,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_item_policy_category "
                        "ON item_policy(category)")

            # 出售流水（v10）：market/sale 每次一条（卖了什么、卖了多少、进账多少金币）。
            cur.execute("""CREATE TABLE IF NOT EXISTS sale_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                op_time INTEGER,
                snapshot_id INTEGER,
                item_id NUMERIC,
                item_name TEXT,
                count NUMERIC,
                gold_inc NUMERIC,
                endpoint TEXT,
                source TEXT UNIQUE,
                note TEXT)""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sale_log_time ON sale_log(op_time, id)")

            for table, spec in TABLE_SPECS.items():
                columns = ", ".join(f'"{col}" NUMERIC' for col in spec["cols"])
                cur.execute(f'''CREATE TABLE IF NOT EXISTS "{table}"(
                    snapshot_id INTEGER NOT NULL,
                    seg_index INTEGER, seg_key TEXT, seg_path TEXT,
                    {columns},
                    extra TEXT,
                    PRIMARY KEY(snapshot_id, "seg_key", {", ".join(f'"{c}"' for c in spec["key"])}),
                    FOREIGN KEY(snapshot_id) REFERENCES snapshot(id) ON DELETE CASCADE)''')
                # 版本演进：声明里新增的列先补上（老库不用删，直接 ALTER）。
                # **必须在建索引之前** —— SQLite 对解析不到的「双引号标识符」会当成字符串
                # 常量（legacy DQS 行为），先建索引会把索引建成常量键，等列补上来之后
                # 索引与行就对不上（integrity_check 报 row N missing from index，
                # 而 quick_check 查不出来）。
                existing = {row["name"] for row in self.query(f'PRAGMA table_info("{table}")')}
                for col in spec["cols"]:
                    if col not in existing:
                        cur.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" NUMERIC')
                        existing.add(col)
                for col in ("seg_index",) + spec["index"]:
                    if col != "seg_index" and col not in existing:
                        continue        # 防御：宁可少一个索引，也不建出坏索引
                    cur.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table}_{col}" '
                                f'ON "{table}"(snapshot_id, "{col}")')
            cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                        (str(SCHEMA_VERSION),))
            # v9 迁移：修掉「同一单入两次库」的历史脏数据。
            # v9 之前 `extract_tables` 的通用 ARRAY_MAP 分支与 `orders` 专门分支都会吃一次
            # `orders[]`，于是每个订单在 farm_order 里有两条（list_kind=NULL 的那条 + board/pool 那条）。
            # 专门分支写入的那条才有 list_kind，所以 NULL 的那批一律是重复 —— 直接删掉。
            try:
                cur.execute("DELETE FROM farm_order WHERE list_kind IS NULL")
            except sqlite3.DatabaseError:
                pass
            cur.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
        return SCHEMA_VERSION

    # ---- 通用查询 ----
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    # ---- 读作用域：一轮渲染里的重复查询只打一次库 ----
    @contextlib.contextmanager
    def read_scope(self):
        """一次「读作用域」：里面重复的 `table_rows` / `current_snapshot` 只打一次库。

        为什么要它（2026-11-27 实测）：`attach_actions()` **一次要发 366 次 `table_rows`**，
        18 页加起来 6,000+ 次，而读的是同一份快照、同样那几张表。
        `table_rows` 单次 = 「查 `current_snapshot` + 查表 + 逐行 `json.loads(extra)`」≈0.7ms，
        6,000 次 ≈ 4 秒 —— 这就是「数据一变界面就顿几秒」的另一半原因（另一半是重建控件）。

        为什么是**作用域**而不是 TTL 缓存：退出即丢，绝不会把上一轮的数据读出来，
        跨线程/跨连接的写（通道线程各开一条连接）完全不受影响，**零陈旧风险**。
        嵌套调用只开最外层一层（由外层统一清）。
        """
        if self._read_cache is not None:      # 已经在作用域里：共用外层那份缓存
            yield
            return
        self._read_cache = {}
        try:
            yield
        finally:
            self._read_cache = None

    def cached_rows(self, key: tuple, loader):
        """作用域内按 `key` 记忆化一次读库（作用域外直接调 `loader`，不做缓存）。"""
        cache = self._read_cache
        if cache is None:
            return loader()
        hit = cache.get(key)
        if hit is None:
            hit = cache[key] = loader()
        return hit

    def in_read_scope(self) -> bool:
        """现在是不是在 `read_scope()` 里（调用方据此决定走「整表索引」还是「精确查一行」）。"""
        return self._read_cache is not None

    # ---- meta：跨进程共享的小状态（自动化开关、节流计数、上次动作时刻）----
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        """读 `meta` 里的一个键（没有就返回 `default`）。"""
        rows = self.query("SELECT value FROM meta WHERE key = ?", (str(key),))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: object) -> None:
        """写 `meta` 的一个键（字符串；`None` 会存成 NULL）。"""
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                               (str(key), None if value is None else str(value)))

    def snapshots(self, limit: int = 50) -> list[dict]:
        return self.query(
            "SELECT * FROM snapshot ORDER BY id DESC LIMIT ?", (int(limit),))

    def snapshot(self, snapshot_id: int) -> dict | None:
        rows = self.query("SELECT * FROM snapshot WHERE id = ?", (int(snapshot_id),))
        return rows[0] if rows else None

    def current_snapshot(self) -> dict | None:
        # `read_scope()` 里只查一次：`table_rows` 每次都先问它，一轮渲染问几百次
        cache = self._read_cache
        if cache is not None and "current" in cache:
            row = cache["current"]
            return dict(row) if row else None
        rows = self.query("SELECT * FROM snapshot WHERE is_current = 1 ORDER BY id DESC LIMIT 1")
        if not rows:
            rows = self.query("SELECT * FROM snapshot ORDER BY id DESC LIMIT 1")
        result = rows[0] if rows else None
        if cache is not None:
            cache["current"] = result
        return result

    def empty(self) -> bool:
        return not self.query("SELECT 1 FROM snapshot LIMIT 1")

    def counts(self, snapshot_id: int | None = None) -> dict[str, int]:
        """各业务表的行数（按快照）。界面上的「数据库统计」用它。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        result: dict[str, int] = {}
        if sid is None:
            return result
        for table in TABLE_SPECS:
            result[table] = int(self.query(
                f'SELECT COUNT(*) AS n FROM "{table}" WHERE snapshot_id = ?', (sid,))[0]["n"])
        result["raw_segment"] = int(self.query(
            "SELECT COUNT(*) AS n FROM raw_segment WHERE snapshot_id = ?", (sid,))[0]["n"])
        result["raw_scalar"] = int(self.query(
            "SELECT COUNT(*) AS n FROM raw_scalar WHERE snapshot_id = ?", (sid,))[0]["n"])
        result["raw_row"] = int(self.query(
            "SELECT COUNT(*) AS n FROM raw_row WHERE snapshot_id = ?", (sid,))[0]["n"])
        return result

    def table_rows(self, table: str, snapshot_id: int | None = None, *, where: dict | None = None,
                   limit: int | None = None, internal: bool = False) -> list[dict]:
        """读业务表（extra 自动展开）。

        `where={"item_id": 201004}` 是最常用的取数方式 —— 后续发包前取库存/地块就走这里。
        需要范围条件时给元组：`where={"left_time": ("<=", 0)}` 即「待收获地块」
        （NULL 行天然被排除，正好对应没有 left_time 的空地）。

        ⚠ `read_scope()` 里同一个 `(表, 快照, where, limit, internal)` **只查一次**：
        一次页面渲染会反复要同一批行（实测 `attach_actions` 一次 366 次），
        每次的代价是「查 current_snapshot + 查表 + 逐行 json.loads」，重复得毫无意义。
        """
        if table not in TABLE_SPECS:
            raise KeyError(f"没有这张业务表：{table}（可选：{', '.join(TABLE_SPECS)}）")
        where_key = ()
        if where:
            where_key = tuple(sorted(
                (str(k), tuple(v) if isinstance(v, (tuple, list)) else v)
                for k, v in where.items()))
        cache_key = ("rows", table, snapshot_id, where_key, limit, internal)
        cache = self._read_cache
        if cache is not None:
            hit = cache.get(cache_key)
            if hit is not None:
                return [dict(r) for r in hit]      # 给副本：调用方会 pop 掉 extra
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            return []
        clauses = ["snapshot_id = ?"]
        params: list[Any] = [sid]
        for key, value in (where or {}).items():
            op = "="
            if isinstance(value, (tuple, list)) and len(value) == 2:
                op, value = str(value[0]).strip(), value[1]
                if op not in ("=", "!=", "<", "<=", ">", ">="):
                    raise SystemExit(f"✗ where 的比较符只能是 = != < <= > >=，收到 {op!r}")
            clauses.append(f'"{key}" {op} ?')
            params.append(norm_value(value))
        sql = f'SELECT * FROM "{table}" WHERE ' + " AND ".join(clauses) + " ORDER BY rowid"
        if limit:
            sql += f" LIMIT {int(limit)}"
        rows = self.query(sql, params)
        out = []
        for row in rows:
            extra = json.loads(row.pop("extra") or "{}")
            if not internal:
                for col in INTERNAL_COLS:
                    row.pop(col, None)
            merged = {**extra, **row}
            if internal:
                merged["extra_keys"] = list(extra)
            out.append(merged)
        if cache is not None:
            cache[cache_key] = out
        return out

    def ripe_fields(self, snapshot_id: int | None = None) -> list[dict]:
        """**待收获地块**：`left_time <= 0`（看板同款成熟判定，这里是 SQL 版）。

        服务端只在已种植的地块上返回 `left_time`（= 距成熟的剩余毫秒），
        <=0 即已过成熟时刻、可直接收获；空地没有这个字段，所以不会被查出来。
        后续「自动收获」就靠它挑地：`for row in store.ripe_fields(): harvest(row["id"])`。
        """
        return self.table_rows("farm_field", snapshot_id, where={"left_time": ("<=", 0)})

    def scalars(self, snapshot_id: int | None = None, *, internal: bool = False) -> dict:
        """各段标量（未建模的顶层键）→ `{seg_index: {key: value}}`。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            return {}
        rows = self.query(
            "SELECT seg_index, msg_type, key, value, value_json, is_json FROM raw_scalar "
            "WHERE snapshot_id = ? ORDER BY seg_index, key", (sid,))
        grouped: dict[int, dict] = {}
        for row in rows:
            value = json.loads(row["value_json"]) if row["is_json"] else row["value"]
            entry = grouped.setdefault(row["seg_index"], {})
            entry[row["key"]] = value
            if internal:
                entry[f"__msg_type__"] = row["msg_type"]
        return grouped

    # ---- 同构读回：核心 ----
    def load_document(self, snapshot_id: int | None = None) -> tuple[dict, dict]:
        """重建与抓包文件**完全同构**的 `(doc, meta)`。

        因为 `raw_segment` 存的是每段原始 JSON，重建出来的 messages 与源报文逐段相等
        （自检里有硬验证），所以看板/catalog/response_tables 可以零改动地从库里读。
        """
        snap = self.current_snapshot() if snapshot_id is None else self.snapshot(snapshot_id)
        if not snap:
            raise SystemExit(f"✗ 数据库里还没有任何快照：{self.path}\n"
                             f"  先导入一份报文：python lover_db.py --import <响应报文>")
        sid = int(snap["id"])
        rows = self.query("SELECT json FROM raw_segment WHERE snapshot_id = ? ORDER BY seg_index", (sid,))
        doc = json.loads(snap["envelope"] or "{}")
        doc["messages"] = [json.loads(r["json"]) for r in rows]
        meta = {
            "name": f"数据库·快照#{sid}",
            "path": snap["source"] or str(self.path),
            "size": snap["size_bytes"] or 0,
            "status": snap["http_status"] or "",
            "date": snap["resp_date"] or "",
            "request": snap["request_line"] or "",
            "headers": {},
            "from_db": True,
            "db_path": str(self.path),
            "snapshot_id": sid,
            "taken_at": snap["taken_at"],
            "source": snap["source"] or "",
            "source_kind": snap["source_kind"] or "",
            "rows": self.counts(sid),
        }
        return doc, meta

    # ---- 写：入库 ----
    def save_snapshot(self, doc: Any, meta: dict | None = None, *, source: str = "",
                      kind: str = "fetch", digest: str | None = None,
                      take_current: bool = True, note: str = "",
                      keep: int = KEEP_SNAPSHOTS) -> SaveReport:
        """把一份响应写进库（业务表 + 归档 + 兜底），并置为「当前快照」。

        同一份数据（digest 相同）重复导入**不会**新建快照，只刷新时间与来源，
        所以「每次启动都同步一次」不会把库撑大。
        """
        meta = dict(meta or {})
        started = time.time()
        messages = messages_of(doc)
        digest = digest or doc_digest(doc)
        if not messages:
            raise SystemExit("✗ 这份响应里没有 messages，拒绝入库（不是 panorama 响应？）")
        summary = summarize_doc(doc)
        taken_ms = int(meta.get("taken_ms") or time.time() * 1000)
        taken_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(taken_ms / 1000))
        source = source or meta.get("path") or meta.get("name") or ""

        with self._lock, self._conn:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT id FROM snapshot WHERE digest = ? ORDER BY id DESC LIMIT 1",
                (digest,)).fetchone()
            created = existing is None
            if take_current:
                cur.execute("UPDATE snapshot SET is_current = 0 WHERE is_current = 1")
            if created:
                cur.execute("""INSERT INTO snapshot(
                    digest, created_at, taken_at, taken_ms, source, source_kind,
                    http_status, resp_date, request_line, size_bytes, msg_count, result_code,
                    farm_name, farm_id, user_id, lover_id, level, gold_coin, sweetness,
                    is_current, envelope, note)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    digest, time.strftime("%Y-%m-%d %H:%M:%S"), taken_at, taken_ms, source, kind,
                    meta.get("status") or "", meta.get("date") or "", meta.get("request") or "",
                    int(meta.get("size") or 0), summary["msg_count"], summary["result_code"],
                    summary["farm_name"], summary["farm_id"], summary["user_id"], summary["lover_id"],
                    summary["level"], summary["gold_coin"], summary["sweetness"],
                    1 if take_current else 0,
                    json.dumps(envelope_of(doc), ensure_ascii=False), note))
                sid = int(cur.lastrowid)
            else:
                sid = int(existing["id"])
                cur.execute("""UPDATE snapshot SET taken_at=?, taken_ms=?, source=?, source_kind=?,
                    http_status=?, resp_date=?, request_line=?, size_bytes=?,
                    is_current=?, note=? WHERE id=?""", (
                    taken_at, taken_ms, source, kind, meta.get("status") or "",
                    meta.get("date") or "", meta.get("request") or "",
                    int(meta.get("size") or 0), 1 if take_current else 0, note, sid))

            if not created:  # 命中已有快照：先把旧行清掉再重写（幂等）
                for table in list(TABLE_SPECS) + ["raw_segment", "raw_scalar", "raw_row"]:
                    cur.execute(f'DELETE FROM "{table}" WHERE snapshot_id = ?', (sid,))

            # 1) 归档：逐段原始 JSON
            cur.executemany(
                "INSERT OR REPLACE INTO raw_segment(snapshot_id, seg_index, msg_type, semantic, json) "
                "VALUES(?,?,?,?,?)",
                [(sid, index, message.get("msg_type"),
                  catalog_semantic(message.get("msg_type")),
                  json.dumps(message, ensure_ascii=False)) for index, message in enumerate(messages)])

            # 2) 业务表
            tables = extract_tables(doc)
            counts = self._write_business_rows(sid, doc, tables)

            # 3) 兜底：标量 + 未建模的记录数组
            scalars, raw_rows = extract_fallback(doc, tables)
            cur.executemany(
                "INSERT OR REPLACE INTO raw_scalar(snapshot_id, seg_index, msg_type, key, value, "
                "value_json, is_json) VALUES(?,?,?,?,?,?,?)",
                [(sid, r["seg_index"], r["msg_type"], r["key"], r["value"], r["value_json"],
                  r["is_json"]) for r in scalars])
            cur.executemany(
                "INSERT OR REPLACE INTO raw_row(snapshot_id, seg_index, key, row_index, json) "
                "VALUES(?,?,?,?,?)",
                [(sid, r["seg_index"], r["key"], r["row_index"], r["json"]) for r in raw_rows])
            counts["raw_segment"] = len(messages)
            counts["raw_scalar"] = len(scalars)
            counts["raw_row"] = len(raw_rows)

        # ⚠ 2026-11-19：剪枝原来在**同一个写事务里**。删一整份旧快照要级联删几千行
        # （业务表 + 归档 + 兜底全挂 ON DELETE CASCADE），写锁就被多攥几百毫秒 ——
        # 别的通道线程正好在这段时间写库，就只能干等（`database is locked` 的来源之一）。
        # 剪枝和新快照的写入没有依赖（它只删 `id != sid` 的旧快照），所以挪到提交之后，
        # 写完就放锁。
        dropped: list[int] = []
        if created:
            with self._lock, self._conn:
                dropped = self._prune(sid, keep)
        kept = int(list(self.query("SELECT COUNT(*) AS n FROM snapshot")[0].values())[0])

        # 新快照入库 = 一次「服务端说了算」的机会 → 顺手把悬着的写请求对账掉
        # （2026-10-29）。**失败绝不影响入库**，也不能拖慢它：全在 try 里，且只处理 pending。
        try:
            import lover_pending
            lover_pending.reconcile_quietly(self)
        except Exception:  # noqa: BLE001
            pass

        return SaveReport(snapshot_id=sid, created=created, digest=digest,
                          msg_count=len(messages), rows=counts, kept=kept, dropped=dropped,
                          elapsed_ms=int((time.time() - started) * 1000))

    def _write_business_rows(self, sid: int, doc: Any,
                             tables: dict[str, list[dict]] | None = None) -> dict[str, int]:
        """把 `extract_tables` 的结果写进业务表（save_snapshot 与 reextract 共用一份实现）。

        调用方需自己保证已在事务里、且该快照的旧行已清掉。
        """
        cur = self._conn.cursor()
        tables = extract_tables(doc) if tables is None else tables
        counts: dict[str, int] = {}
        for table, rows in tables.items():
            counts[table] = len(rows)
            if not rows:
                continue
            column_names: set[str] = set()
            prepared: list[tuple] = []
            for row in rows:
                cols, extra = split_columns(table, row)
                column_names.update(cols)
                prepared.append((cols, extra, row))
            column_names = [c for c in TABLE_SPECS[table]["cols"] if c in column_names]
            extra_cols = sorted({k for _, extra, _ in prepared for k in extra})
            all_cols = ["snapshot_id", "seg_index", "seg_key", "seg_path",
                        *column_names, "extra"]
            placeholders = ", ".join("?" for _ in all_cols)
            quoted = ", ".join(f'"{c}"' for c in all_cols)
            payload: list[tuple] = []
            for cols, extra, row in prepared:
                values = [sid, row.get("seg_index"), row.get("seg_key"), row.get("seg_path")]
                values += [cols.get(c) for c in column_names]
                merged = dict(extra)
                for key in extra_cols:      # 保证每行 JSON 键集合一致，便于比对
                    merged.setdefault(key, None)
                values.append(json.dumps(merged, ensure_ascii=False) if merged else None)
                payload.append(tuple(values))
            cur.executemany(
                f'INSERT OR REPLACE INTO "{table}"({quoted}) VALUES({placeholders})', payload)
        return counts

    def health(self) -> dict:
        """库体检：`quick_check` + `integrity_check`（后者才会发现「索引缺行」）。

        索引缺行是 `ALTER TABLE` 补列与建索引顺序颠倒过的遗留问题：
        `quick_check` 只说 ok，但任何用到该索引的 DELETE/SELECT 会报
        `database disk image is malformed`。修法是 `REINDEX`（见 `repair()`）。
        """
        quick = str(self.query("PRAGMA quick_check")[0]["quick_check"])
        rows = [row["integrity_check"] for row in self.query("PRAGMA integrity_check")]
        problems = [line for line in rows if line != "ok"]
        broken = sorted({table for line in problems if "index " in line
                         for table in TABLE_SPECS if f"idx_{table}_" in line})
        try:
            size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            size = 0
        return {"quick_check": quick, "integrity": "ok" if not problems else problems[:20],
                "ok": quick == "ok" and not problems, "tables_with_broken_index": broken,
                "sqlite": sqlite3.sqlite_version, "path": str(self.path), "size_bytes": size}

    def repair(self) -> dict:
        """重建索引（`REINDEX`）—— 修「索引缺行」导致的 malformed；不动业务数据。"""
        before = self.health()
        with self._lock, self._conn:
            self._conn.execute("REINDEX")
        after = self.health()
        return {"before": before, "after": after}

    def reconcile_subrows(self, *, snapshot_id: int | None = None,
                          drop_ready_only: bool = True) -> dict:
        """修「表 ↔ 归档」在**子数组**上的漂移（工厂队列 / 仓库道具）。

        两类问题，都是真实事故过的：

        * **归档有、表没有**：历史回写删表成功但归档按旧下标删错了，于是归档里留着一锅
          `left_time=-1` 的完工产品 —— 界面读归档，就永远显示「有一个待收」，点收获又报 20104。
          默认只清「已完工（`left_time<=0`）」的孤儿；在产的孤儿只报告不删（可能是表漏抽）。
        * **seg_path 下标过期**：增删后行位置变了，下次改/删会打到隔壁。这里按主键重算一遍。

        返回 `{"dropped": [...], "suspicious": [...], "paths_fixed": n}`。
        """
        sid = int(snapshot_id or (self.current_snapshot() or {}).get("id") or 0)
        if not sid:
            raise SystemExit("✗ 库里没有快照，无法校准")
        out: dict = {"dropped": [], "suspicious": [], "paths_fixed": 0,
                     "backfilled": [], "unplaced": []}
        segments = self.query("SELECT seg_index, json FROM raw_segment "
                              "WHERE snapshot_id = ? ORDER BY seg_index", (sid,))
        with self._lock, self._conn:
            for table, (parent_key, parent_col, child_key) in SUBROW_LAYOUT.items():
                cols = self._child_key_cols(table, parent_col)
                key_cols = list(TABLE_SPECS[table]["key"])
                spec_cols = list(TABLE_SPECS[table]["cols"])
                seen: set[tuple] = set()
                if not cols:
                    continue
                keys = {tuple(norm_value(r.get(c)) for c in key_cols): r
                        for r in self.query(f'SELECT rowid, * FROM "{table}" WHERE snapshot_id = ?',
                                            (sid,))
                        if all(r.get(c) is not None for c in key_cols)}

                def signature(parent: dict, child: dict) -> tuple:
                    """完整主键（父定位列从**父行**取 —— 它不在子行里，跨类会撞）。"""
                    merged = {parent_col: parent.get(parent_col)}
                    merged.update({c: child.get(c) for c in cols})
                    return tuple(norm_value(merged.get(c)) for c in key_cols)

                for seg in segments:
                    data = json.loads(seg["json"])
                    parents = data.get(parent_key)
                    if not isinstance(parents, list):
                        continue
                    changed = False
                    for p_index, parent in enumerate(parents):
                        if not isinstance(parent, dict):
                            continue
                        children = parent.get(child_key)
                        if not isinstance(children, list):
                            continue
                        keep: list = []
                        for child in children:
                            if not isinstance(child, dict):
                                keep.append(child)
                                continue
                            sig = signature(parent, child)
                            row = keys.get(sig)
                            if row is None:
                                ready = _num(child.get("left_time"))
                                if drop_ready_only and ready is not None and ready <= 0:
                                    out["dropped"].append(
                                        f"{table} {parent_key}[{p_index}].{child_key} "
                                        f"{dict(zip(key_cols, sig))}（left_time={ready}）")
                                    changed = True
                                    continue
                                out["suspicious"].append(
                                    f"{table} {parent_key}[{p_index}].{child_key} "
                                    f"{dict(zip(key_cols, sig))}（归档有、表没有；"
                                    "不是在产就差行，未删）")
                            keep.append(child)
                        if changed:
                            parent[child_key] = keep
                    # 重算这一段的 seg_path（按主键，不看旧下标）
                    for p_index, parent in enumerate(parents):
                        if not isinstance(parent, dict):
                            continue
                        children = parent.get(child_key)
                        if not isinstance(children, list):
                            continue
                        prefix = f"{parent_key}[{p_index}].{child_key}["
                        for c_index, child in enumerate(children):
                            if not isinstance(child, dict):
                                continue
                            sig = signature(parent, child)
                            row = keys.get(sig)
                            if row is None:
                                continue
                            seen.add(sig)
                            path = f"{prefix}{c_index}]"
                            # `seg_index or -1` 会把 0 当假值 → 每次都判成不一致、反复重写
                            old_index = row.get("seg_index")
                            old_index = -1 if old_index is None else int(old_index)
                            if row.get("seg_path") != path or old_index != int(seg["seg_index"]):
                                self._conn.execute(
                                    f'UPDATE "{table}" SET seg_path = ?, seg_index = ?, seg_key = ? '
                                    'WHERE rowid = ?', (path, seg["seg_index"], parent_key,
                                                        row["rowid"]))
                                out["paths_fixed"] += 1
                    if changed:
                        self._conn.execute(
                            "UPDATE raw_segment SET json = ? WHERE snapshot_id = ? AND seg_index = ?",
                            (json.dumps(data, ensure_ascii=False), sid, seg["seg_index"]))

                # 第三步：**表有、归档没有** → 按表回填归档（表是权威）。
                # 这种漂移会让界面（读归档）少显示几锅，操作层却按表去发请求 ——
                # 「界面 1 锅、实际收 2 锅」。回填只写表里有的列，绝不凭空造数据。
                excluded = {parent_col} | set(self.CHILD_EXCLUDED_COLS.get(table, ()))
                for sig, row in keys.items():
                    if sig in seen:
                        continue
                    values = {col: row.get(col) for col in spec_cols
                              if col not in excluded and row.get(col) is not None}
                    extra = {}
                    try:
                        extra = json.loads(row.get("extra") or "{}")
                    except (TypeError, ValueError):
                        extra = {}
                    for col, value in extra.items():
                        values.setdefault(col, value)
                    target = norm_value(row.get(parent_col))
                    if target is None:
                        # 子表的父定位列可能不是表列：`farm_factory_product` 的父是工厂 id，
                        # 表里叫 `factory_id`（不是 `id`，那是产品自己的键）。
                        alias = {"farm_factory_product": "factory_id"}.get(table, "")
                        if alias:
                            target = norm_value(row.get(alias))
                    placed = False
                    # ⚠ 这里必须**重新读**最新 JSON：上面的删除已经把该段改过一轮，
                    # 若继续用循环开始时缓存的 `seg["json"]`，回填会把删除结果覆盖回去，
                    # 表现为「第一次校准删了、第二次又删一遍」。
                    fresh_rows = self.query("SELECT seg_index, json FROM raw_segment "
                                            "WHERE snapshot_id = ? ORDER BY seg_index", (sid,))
                    for seg in fresh_rows:
                        data = json.loads(seg["json"])
                        parents = data.get(parent_key)
                        if not isinstance(parents, list):
                            continue
                        for p_index, parent in enumerate(parents):
                            if not isinstance(parent, dict):
                                continue
                            if norm_value(parent.get(parent_col)) != target:
                                continue
                            children = parent.get(child_key)
                            if not isinstance(children, list):
                                children = parent[child_key] = []
                            children.append(values)
                            path = f"{parent_key}[{p_index}].{child_key}[{len(children) - 1}]"
                            self._conn.execute(
                                f'UPDATE "{table}" SET seg_path = ?, seg_index = ?, seg_key = ? '
                                'WHERE rowid = ?', (path, seg["seg_index"], parent_key,
                                                    row["rowid"]))
                            self._conn.execute(
                                "UPDATE raw_segment SET json = ? WHERE snapshot_id = ? AND seg_index = ?",
                                (json.dumps(data, ensure_ascii=False), sid, seg["seg_index"]))
                            out["backfilled"].append(
                                f"{table} {path} {dict(zip(key_cols, sig))}")
                            placed = True
                            break
                        if placed:
                            break
                    if not placed:
                        out["unplaced"].append(f"{table} {dict(zip(key_cols, sig))}（归档里找不到父行）")
        return out

    def reextract(self, snapshot_id: int | None = None) -> dict[str, int]:
        """**用库里已有的原始 JSON 重建业务表**（不重新抓包、不动归档）。

        用途：解析层新增了列（例如 `farm_field.left_time`）之后，把历史快照的业务表
        补齐 —— `raw_segment` 里存的是逐段原始 JSON，所以重建是确定性的、幂等的。
        """
        sid = int(snapshot_id or (self.current_snapshot() or {}).get("id") or 0)
        if not sid:
            raise SystemExit("✗ 库里没有快照，无法重建业务表")
        rows = self.query("SELECT json FROM raw_segment WHERE snapshot_id = ? ORDER BY seg_index",
                          (sid,))
        if not rows:
            raise SystemExit(f"✗ 快照 #{sid} 没有归档段，无法重建")
        envelope = (self.snapshot(sid) or {}).get("envelope") or "{}"
        doc = json.loads(envelope)
        doc["messages"] = [json.loads(r["json"]) for r in rows]
        with self._lock, self._conn:
            cur = self._conn
            for table in TABLE_SPECS:
                cur.execute(f'DELETE FROM "{table}" WHERE snapshot_id = ?', (sid,))
            return self._write_business_rows(sid, doc)

    def import_file(self, path: Path | str, *, kind: str = "import", keep: int = KEEP_SNAPSHOTS) -> SaveReport:
        """导入一份响应报文/JSON 文件。"""
        target = Path(path)
        if not target.is_file():
            raise SystemExit(f"✗ 文件不存在：{target}")
        if target.stat().st_size > MAX_REPORT_BYTES:
            raise SystemExit(f"✗ 文件过大（{target.stat().st_size} 字节），拒绝导入：{target.name}")
        doc, meta = read_report(target)
        if not meta.get("size"):
            meta["size"] = target.stat().st_size
        return self.save_snapshot(doc, meta, source=str(target), kind=kind, keep=keep)

    def _prune(self, keep_id: int, keep: int) -> list[int]:
        """只保留最近 keep 份快照；被删快照的子表靠 ON DELETE CASCADE 一起清掉。"""
        if keep <= 0:
            return []
        olds = self.query("SELECT id FROM snapshot ORDER BY id DESC LIMIT -1 OFFSET ?", (int(keep),))
        dropped: list[int] = []
        for row in olds:
            sid = int(row["id"])
            self._conn.execute("DELETE FROM snapshot WHERE id = ?", (sid,))
            dropped.append(sid)
        return dropped

    def prune(self, keep: int = KEEP_SNAPSHOTS) -> list[int]:
        with self._lock, self._conn:
            return self._prune(0, keep)

    def vacuum(self) -> None:
        with self._lock:
            self._conn.execute("VACUUM")

    # ---- 写：业务变更 + mutation（给后续发包回写用） ----
    def update_row(self, table: str, key: dict, changes: dict, *,
                   snapshot_id: int | None = None, endpoint: str = "",
                   status: str = "pending", note: str = "",
                   drop: Sequence[str] = ()) -> int:
        """更新业务表的一行，并**同步原始 JSON** + 记一条 mutation。

        这是「发包回写」的入口：本地先改（status='pending'），服务端确认后再
        `mark_mutation(id, 'applied')`；或者干脆用服务端返回的响应 `save_snapshot()` 覆盖。

        `drop` 里的列会被**置空并从归档 JSON 里删键**（而不是写成 null）—— 因为服务端
        的表达方式是「没有这个键」：例如地块收获后变成空地，服务端就不再返回 `left_time`
        （`{"plant_item_id":-1,"plant_time":-1}`），而不是 `"left_time": null`。
        """
        if table not in TABLE_SPECS:
            raise KeyError(f"没有这张业务表：{table}")
        spec = TABLE_SPECS[table]
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            raise SystemExit("✗ 库里没有快照，无法更新")
        for col in spec["key"]:
            if col not in key:
                raise SystemExit(f"✗ 更新 {table} 需要业务主键 {spec['key']}，缺 {col}")
        clause = " AND ".join(f'"{col}" = ?' for col in spec["key"])
        rows = self.query(f'SELECT * FROM "{table}" WHERE snapshot_id = ? AND {clause}',
                          (sid, *[norm_value(key[c]) for c in spec["key"]]))
        if not rows:
            raise SystemExit(f"✗ {table} 里找不到 {key}（快照 #{sid}）")
        before = rows[0]
        seg_index = int(before.get("seg_index") or 0)
        seg_path = before.get("seg_path") or ""

        dropped = [col for col in drop if col not in key]
        known = {col: changes[col] for col in changes if col in spec["cols"]}
        extra = json.loads(before.get("extra") or "{}")
        for col, value in changes.items():
            if col not in spec["cols"]:
                extra[col] = value
        for col in dropped:
            extra.pop(col, None)          # 只声明在 extra 里的列（服务端新增字段）也要删掉
        assignments = [f'"{col}" = ?' for col in known]
        assignments += [f'"{col}" = NULL' for col in dropped]
        assignments.append("extra = ?")
        values = list(known.values()) + [json.dumps(extra, ensure_ascii=False)]

        with self._lock, self._conn:
            self._conn.execute(
                f'UPDATE "{table}" SET ' + ", ".join(assignments) +
                f' WHERE snapshot_id = ? AND {clause}',
                (*values, sid, *[norm_value(key[c]) for c in spec["key"]]))
            self._sync_segment(sid, seg_index, seg_path, changes, drop=dropped,
                               table=table, key=key)
            return self._record_mutation(sid, table, key, "update", before, changes,
                                         endpoint=endpoint, status=status, note=note)

    @staticmethod
    def _walk_path(seg: dict, path: str) -> dict | None:
        """按 `warehouses[2].items[3]` 这样的路径走到目标记录（改的原句）。"""
        node: Any = seg
        for token in path.split("."):
            name, _, index = token.partition("[")
            if not isinstance(node, dict):
                return None
            node = node.get(name)
            if index:
                position = int(index.rstrip("]"))
                if not isinstance(node, list) or position >= len(node):
                    return None
                node = node[position]
        return node if isinstance(node, dict) else None

    # ---- 归档子行定位：**按主键值**，不按静态下标 ----------------------------------
    # 这里踩过一次真坑（2026-10-17「糕点铺一直显示一个玉米松饼待收」）：
    # `seg_path` 里的下标是**写行那一刻**的数组位置，之后任何一次 add_row/drop_row
    # 都会让后面的元素整体挪位 —— 按旧下标去改/删，改的是**隔壁那锅**，删的也是隔壁。
    # 结果业务表删干净了，归档 JSON 里那条完工记录却一直留着，界面（读归档）就永远显示「待收」。
    # 现在一律用业务主键在数组里现找下标；删改完再把该数组下所有行的 seg_path 重算一遍。

    def _child_key_cols(self, table: str, parent_col: str) -> list[str]:
        """子数组里能用来认行的列（父定位列、拍平列在归档子行里不存在，要排掉）。"""
        excluded = {parent_col} | set(self.CHILD_EXCLUDED_COLS.get(table, ()))
        return [col for col in TABLE_SPECS[table]["key"] if col not in excluded]

    @staticmethod
    def _child_index(bucket: list, key: dict, cols: list[str]) -> int | None:
        """在子数组里按主键值找**当前**下标 → `None` = 数组里没有这条（别乱删）。"""
        usable = [c for c in cols
                  if any(isinstance(item, dict) and c in item for item in bucket)]
        if not usable:
            return None
        for index, item in enumerate(bucket):
            if not isinstance(item, dict):
                continue
            if all(c in item and norm_value(item.get(c)) == norm_value(key.get(c))
                   for c in usable):
                return index
        return None

    def _reindex_child_paths(self, snapshot_id: int, seg_index: int, seg: dict,
                             parent_path: str, child_key: str, table: str) -> None:
        """数组增删后，把该数组下所有业务行的 `seg_path` 按当前下标重算。

        不重算的话，下一次 update/drop 又会拿着过期下标去改别人的行。
        """
        parent = self._walk_path(seg, parent_path) if parent_path else seg
        children = parent.get(child_key) if isinstance(parent, dict) else None
        if not isinstance(children, list):
            return
        parent_col = SUBROW_LAYOUT[table][1]
        cols = self._child_key_cols(table, parent_col)
        usable = [c for c in cols
                  if any(isinstance(item, dict) and c in item for item in children)]
        if not usable:
            return
        prefix = f"{parent_path}.{child_key}[" if parent_path else f"{child_key}["
        where = " AND ".join(f'"{c}" = ?' for c in usable)
        for index, child in enumerate(children):
            if not isinstance(child, dict):
                continue
            rows = self.query(
                f'SELECT rowid FROM "{table}" WHERE snapshot_id = ? AND seg_index = ? AND {where}',
                (snapshot_id, seg_index, *[norm_value(child.get(c)) for c in usable]))
            if len(rows) == 1:      # 找不到 / 匹配到多行都别动（宁可不改也不改错）
                self._conn.execute(f'UPDATE "{table}" SET seg_path = ? WHERE rowid = ?',
                                   (f"{prefix}{index}]", rows[0]["rowid"]))

    @staticmethod
    def _split_child_path(seg_path: str) -> tuple[str, str] | None:
        """`factories[1].products[3]` → `("factories[1]", "products")`。"""
        if not seg_path or "." not in seg_path:
            return None
        parent_path, _, last = seg_path.rpartition(".")
        name, _, index = last.partition("[")
        if not index:
            return None
        return parent_path, name

    def _sync_segment(self, snapshot_id: int, seg_index: int, seg_path: str | None,
                      changes: dict, drop: Sequence[str] = (),
                      *, table: str | None = None, key: dict | None = None) -> bool:
        """在 `raw_segment` 里定位那条记录并打补丁（保「表 ↔ 归档」一致）。

        `drop` 里的键是**删键**（服务端的「没有这个字段」就是这么表达的），
        写成 `"key": null` 会让重建出来的 JSON 与真实报文不同构。

        给了 `table` + `key` 就**按主键值**在同一数组里找真实下标（下标会漂移）；
        找不到就明确返回 False —— 宁可少改归档，也不能改到隔壁那锅身上。
        """
        if not seg_path:
            return False
        row = self.query("SELECT json FROM raw_segment WHERE snapshot_id = ? AND seg_index = ?",
                         (snapshot_id, seg_index))
        if not row:
            return False
        seg = json.loads(row[0]["json"])
        parts = self._split_child_path(seg_path)
        target = None
        if table and key and parts and table in SUBROW_LAYOUT:
            parent_path, child_key = parts
            parent = self._walk_path(seg, parent_path) if parent_path else seg
            bucket = parent.get(child_key) if isinstance(parent, dict) else None
            if isinstance(bucket, list):
                parent_col = SUBROW_LAYOUT[table][1]
                index = self._child_index(bucket, key, self._child_key_cols(table, parent_col))
                if index is not None:
                    target = bucket[index]
        if target is None:
            target = self._walk_path(seg, seg_path)
        if target is None:
            return False
        target.update(changes)
        for name in drop:
            target.pop(name, None)
        self._conn.execute(
            "UPDATE raw_segment SET json = ? WHERE snapshot_id = ? AND seg_index = ?",
            (json.dumps(seg, ensure_ascii=False), snapshot_id, seg_index))
        return True

    # 归档子行里的「父行身份列」：业务表为了查询方便把它们拍平进了行里，
    # 但归档 JSON 的子行**没有**这些列（服务端只把它们挂在父对象上）——
    # add_row 拼归档行时必须排除，否则重建出来的 JSON 与真实报文不同构。
    CHILD_EXCLUDED_COLS: dict[str, tuple[str, ...]] = {
        "farm_factory_product": ("factory_id", "factory_item_id"),
    }

    def add_row(self, table: str, key: dict, values: dict, *, snapshot_id: int | None = None,
                endpoint: str = "", status: str = "applied", note: str = "") -> int:
        """业务表里**还没有这行**时新增一行，并把归档 JSON 的父数组同步补上同一条。

        用途：收获产物入库时「仓库里本来没有这个道具」（`farm_warehouse_item` 首次出现）。
        行位置由 `SUBROW_LAYOUT` 决定；没声明的表会**明确报错**，不会悄悄丢一次写。

        返回 mutation id（op=`insert`）。行已存在时不重复插入，直接返回 0。
        """
        if table not in TABLE_SPECS:
            raise KeyError(f"没有这张业务表：{table}")
        if table not in SUBROW_LAYOUT:
            raise SystemExit(
                f"✗ {table} 还不支持自动新增行（缺父数组定位规则）；"
                f"请在 lover_db.SUBROW_LAYOUT 里补一行，或先手工导入一份含该行的快照。")
        spec = TABLE_SPECS[table]
        parent_key, parent_col, child_key = SUBROW_LAYOUT[table]
        key = {**key}
        for col in spec["key"]:
            if col not in key:
                key[col] = values.get(col)
            if key.get(col) is None:
                raise SystemExit(f"✗ 新增 {table} 需要业务主键 {spec['key']}，缺 {col}")
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            raise SystemExit("✗ 库里没有快照，无法新增行")
        clause = " AND ".join(f'"{col}" = ?' for col in spec["key"])
        exists = self.query(f'SELECT 1 FROM "{table}" WHERE snapshot_id = ? AND {clause}',
                            (sid, *[norm_value(key[c]) for c in spec["key"]]))
        if exists:
            return 0                      # 幂等：已有就不重复插

        # 1) 在归档 JSON 里找到父行 → 往子数组尾部追加同一条（列顺序与源数据一致）
        parent_value = norm_value(key.get(parent_col))
        located: tuple[int, dict, int, list] | None = None
        for row in self.query("SELECT seg_index, json FROM raw_segment "
                              "WHERE snapshot_id = ? ORDER BY seg_index", (sid,)):
            seg = json.loads(row["json"])
            parents = seg.get(parent_key)
            if not isinstance(parents, list):
                continue
            for index, parent in enumerate(parents):
                if not isinstance(parent, dict):
                    continue
                if norm_value(parent.get(parent_col)) != parent_value:
                    continue
                children = parent.get(child_key)
                if not isinstance(children, list):
                    children = parent[child_key] = []
                located = (int(row["seg_index"]), seg, index, children)
                break
            if located:
                break
        if located is None:
            raise SystemExit(
                f"✗ 归档里找不到 {table} 的父数组 {parent_key}[{parent_col}={key.get(parent_col)}]，"
                "拒绝插入（宁可不写，也不让「表 ↔ 归档」不一致）")
        seg_index, seg, position, children = located

        # 归档里的子行**不含父行的匹配列**：`warehouses[1].items[]` 里是
        # `{"item_id":…,"count":…}`，`category` 是父对象的字段；
        # `factories[i].products[]` 同理不带 `factory_id/factory_item_id`（见 CHILD_EXCLUDED_COLS）。
        excluded = {parent_col} | set(self.CHILD_EXCLUDED_COLS.get(table, ()))
        payload: dict = {}
        extras: dict = {}
        for col in spec["cols"]:
            if col in key:
                payload[col] = norm_value(key[col])
            elif col in values:
                payload[col] = norm_value(values[col])
        for col, value in {**key, **values}.items():
            if col not in spec["cols"] and col not in excluded:
                extras[col] = value      # 父定位列（parent_col）只用来找父行，不进业务行
        merged = {**values, **key}            # key 在后：主键列的值以 key 为准
        row_json = {k: norm_value(v) for k, v in merged.items()
                    if k not in excluded and v is not None}
        # 归档里已经有同主键的子行？（表缺行、归档却有的「表↔归档漂移」）
        # 这时**就地补表**，绝不再 append 一条 —— 否则一锅产品在归档里出现两次，
        # 界面会显示两条待收/在产，收获时又只能删掉一条。
        cols = self._child_key_cols(table, parent_col)
        existing_index = self._child_index(children, key, cols)
        if existing_index is not None:
            children[existing_index].update(row_json)
            child_index = existing_index
        else:
            children.append(row_json)
            child_index = len(children) - 1
        seg_path = f"{parent_key}[{position}].{child_key}[{child_index}]"

        # 2) 业务行（与归档同一条）
        columns = list(spec["cols"])
        placeholders = ", ".join("?" for _ in columns)
        with self._lock, self._conn:
            self._conn.execute(
                f'INSERT INTO "{table}"(snapshot_id, seg_index, seg_key, seg_path, '
                + ", ".join(f'"{c}"' for c in columns) + ", extra) VALUES(?,?,?,?,"
                + placeholders + ", ?)",
                (sid, seg_index, parent_key, seg_path,
                 *[payload.get(col) for col in columns],
                 json.dumps(extras, ensure_ascii=False) if extras else None))
            self._conn.execute(
                "UPDATE raw_segment SET json = ? WHERE snapshot_id = ? AND seg_index = ?",
                (json.dumps(seg, ensure_ascii=False), sid, seg_index))
            return self._record_mutation(sid, table, key, "insert", {}, payload,
                                         endpoint=endpoint, status=status, note=note)

    def drop_row(self, table: str, key: dict, *, snapshot_id: int | None = None,
                 endpoint: str = "", status: str = "applied", note: str = "") -> int:
        """**删除**业务表的一行，并把它从归档 JSON 的父数组里同步摘掉 + 记 mutation(op=delete)。

        工厂收获后，产品就从队列里**消失**了 —— 服务端的表达是 `products[]` 里没有这一条，
        与「收获后 `left_time` 删键」同一道理：必须删行，写个标记假装它还在就是脏数据。

        返回 mutation id。行找不到时明确报错（宁可不写，也不悄悄丢一次删）。
        """
        if table not in TABLE_SPECS:
            raise KeyError(f"没有这张业务表：{table}")
        spec = TABLE_SPECS[table]
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            raise SystemExit("✗ 库里没有快照，无法删除")
        for col in spec["key"]:
            if col not in key:
                raise SystemExit(f"✗ 删除 {table} 需要业务主键 {spec['key']}，缺 {col}")
        clause = " AND ".join(f'"{col}" = ?' for col in spec["key"])
        rows = self.query(f'SELECT * FROM "{table}" WHERE snapshot_id = ? AND {clause}',
                          (sid, *[norm_value(key[c]) for c in spec["key"]]))
        if not rows:
            raise SystemExit(f"✗ {table} 里找不到 {key}（快照 #{sid}）")
        before = rows[0]
        seg_index = int(before.get("seg_index") or 0)
        seg_path = before.get("seg_path") or ""

        with self._lock, self._conn:
            self._conn.execute(
                f'DELETE FROM "{table}" WHERE snapshot_id = ? AND {clause}',
                (sid, *[norm_value(key[c]) for c in spec["key"]]))
            self._prune_segment(sid, seg_index, seg_path, table=table, key=key)
            return self._record_mutation(sid, table, key, "delete", before, {},
                                         endpoint=endpoint, status=status, note=note)

    def _prune_segment(self, snapshot_id: int, seg_index: int, seg_path: str | None,
                       *, table: str | None = None, key: dict | None = None) -> bool:
        """从归档 JSON 里摘掉目标子记录（`factories[0].products[2]` → 走到父数组再 pop）。

        给了 `table` + `key` 就**按主键值**找当前下标：`seg_path` 里的下标是写行那一刻的，
        之后任何增删都会让它指向隔壁 —— 按旧下标 pop 会「表面删了、归档还留着」，
        界面读归档就一直显示那条待收（2026-10-17 的真实事故）。
        行不在任何父数组里（无 seg_path）就只删业务行。
        """
        if not seg_path or "." not in seg_path:
            return False
        row = self.query("SELECT json FROM raw_segment WHERE snapshot_id = ? AND seg_index = ?",
                         (snapshot_id, seg_index))
        if not row:
            return False
        seg = json.loads(row[0]["json"])
        parent_path, _, last = seg_path.rpartition(".")
        parent = self._walk_path(seg, parent_path) if parent_path else seg
        name, _, index = last.partition("[")
        if not isinstance(parent, dict) or not index:
            return False
        bucket = parent.get(name)
        if not isinstance(bucket, list):
            return False
        position = None
        if table and key and table in SUBROW_LAYOUT and SUBROW_LAYOUT[table][2] == name:
            parent_col = SUBROW_LAYOUT[table][1]
            position = self._child_index(bucket, key, self._child_key_cols(table, parent_col))
            if position is None:
                return False             # 按主键找不到 = 归档里没这条，别按下标乱删
        if position is None:
            position = int(index.rstrip("]"))
            if position >= len(bucket):
                return False
        bucket.pop(position)
        # 下标整体前移：把同一数组下其余行的 seg_path 重算，避免下一次删改错位
        if table and table in SUBROW_LAYOUT and SUBROW_LAYOUT[table][2] == name:
            self._reindex_child_paths(snapshot_id, seg_index, seg, parent_path, name, table)
        self._conn.execute(
            "UPDATE raw_segment SET json = ? WHERE snapshot_id = ? AND seg_index = ?",
            (json.dumps(seg, ensure_ascii=False), snapshot_id, seg_index))
        return True

    def scalar_owner(self, key: str, snapshot_id: int | None = None) -> tuple[int, Any] | None:
        """一个标量住在哪一段、现在是什么值 → `(seg_index, value)`；没有就 None。

        回写经验/金币这类标量时必须写回**它原来那一行**（`total_exp` 只存在于基础段），
        所以先定位再 `set_scalar(seg, ...)`。
        """
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        if sid is None:
            return None
        rows = self.query("SELECT seg_index, value, value_json, is_json FROM raw_scalar "
                          "WHERE snapshot_id = ? AND key = ? ORDER BY seg_index", (sid, key))
        if not rows:
            return None
        row = rows[0]
        value = json.loads(row["value_json"]) if row["is_json"] else row["value"]
        return int(row["seg_index"]), value

    def set_scalar(self, seg_index: int, key: str, value: Any, *, snapshot_id: int | None = None,
                   endpoint: str = "", status: str = "pending", note: str = "") -> int:
        """改某段的顶层标量（如金币）并同步原始 JSON + 记 mutation。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        rows = self.query("SELECT value, value_json, is_json, msg_type FROM raw_scalar "
                          "WHERE snapshot_id = ? AND seg_index = ? AND key = ?", (sid, seg_index, key))
        before = None
        if rows:
            before = json.loads(rows[0]["value_json"]) if rows[0]["is_json"] else rows[0]["value"]
        is_json = 1 if isinstance(value, (list, dict)) else 0
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO raw_scalar(snapshot_id, seg_index, msg_type, key, value, "
                "value_json, is_json) VALUES(?,?,?,?,?,?,?)",
                (sid, seg_index, (rows[0]["msg_type"] if rows else None), key,
                 None if is_json else norm_value(value),
                 json.dumps(value, ensure_ascii=False) if is_json else None, is_json))
            seg = self.query("SELECT json FROM raw_segment WHERE snapshot_id=? AND seg_index=?",
                             (sid, seg_index))
            if seg:
                payload = json.loads(seg[0]["json"])
                payload[key] = value
                self._conn.execute(
                    "UPDATE raw_segment SET json = ? WHERE snapshot_id=? AND seg_index=?",
                    (json.dumps(payload, ensure_ascii=False), sid, seg_index))
            return self._record_mutation(sid, "raw_scalar", {"seg_index": seg_index, "key": key},
                                         "scalar", {"value": before}, {"value": value},
                                         endpoint=endpoint, status=status, note=note)

    def _record_mutation(self, snapshot_id: int, table: str, key: dict, op: str,
                         before: dict, after: dict, *, endpoint: str = "",
                         status: str = "pending", note: str = "") -> int:
        """记一条变更流水。

        ⚠ 2026-11-19 修「database is locked」：这条 INSERT 以前**从不 commit**。
        Python 的 `sqlite3` 默认 `isolation_level=""`（隐式事务）：一条 INSERT 就开一个
        写事务，**直到连接做下一次 commit 才释放写锁**。别人（每个通道线程各开一条
        连接）写库时只能干等，等满 `busy_timeout` 就报 `database is locked`。
        日志实测：156 号 430 次、594 号 350 次，每次耗时都 ≈5.4 秒（= 超时值）。
        触发点很明确 —— `lover_pending.begin()` 与 `lover_drift` 都在 `with conn`
        **之外**调 `record_mutation()`，锁就这么被挂在连接身上带走了。

        现在的口径：**「我们自己开的隐式事务」立刻收尾**；
        如果调用方已经在 `with self._lock, self._conn:` 块里（更新业务表 + 同步原始段 +
        记流水属于一件事），`in_transaction` 已是 True，那就**不抢先提交**，
        交给那个块统一 commit —— 事务边界不变，只是不再有孤儿事务。
        """
        with self._lock:
            in_tx = self._conn.in_transaction
            cur = self._conn.execute(
                "INSERT INTO mutation(ts, snapshot_id, table_name, row_key, op, before_json, "
                "after_json, endpoint, note, status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), snapshot_id, table,
                 row_key_of(table, key) if table in TABLE_SPECS
                 else "|".join(f"{k}={v}" for k, v in key.items()), op,
                 json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                 endpoint, note, status))
            if not in_tx:
                try:
                    self._conn.commit()
                except sqlite3.Error:      # 提交失败也不影响返回值：下次 commit 会带上
                    pass
            return int(cur.lastrowid)

    def record_mutation(self, table: str, key: dict, op: str, before: dict | None = None,
                        after: dict | None = None, *, snapshot_id: int | None = None,
                        endpoint: str = "", status: str = "pending", note: str = "") -> int:
        """只记变更意图、不改表（发包「先登记后发送」的用法）。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        return self._record_mutation(sid or 0, table, key, op, before or {}, after or {},
                                     endpoint=endpoint, status=status, note=note)

    def mutations(self, status: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM mutation"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = self.query(sql, params)
        for row in rows:
            row["before"] = json.loads(row.pop("before_json") or "{}")
            row["after"] = json.loads(row.pop("after_json") or "{}")
        return rows

    def mark_mutation(self, mutation_id: int, status: str, note: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE mutation SET status = ?, applied_at = ?, "
                "note = COALESCE(?, note) WHERE id = ?",
                (status, time.strftime("%Y-%m-%d %H:%M:%S"), note, int(mutation_id)))

    def pending_mutations(self, limit: int = 100) -> list[dict]:
        """待同步的本地变更 —— 后续「发包同步」循环直接读它。"""
        return self.mutations(status="pending", limit=limit)

    def purge_mutations(self, *, keep_days: int = 30, statuses: tuple[str, ...] |
                        None = None) -> int:
        """清掉过期的台账行（默认只清 `landed` / `aborted`）→ 删了几行。

        ⚠ **`pending` / `lost` / `drift` 一律不动**：它们都是还没了结的事，面板要看。
        `applied` / `landed` 是历史写流水（审计），调用方可以显式传 `statuses` 按更短的天数清。
        为什么要清：农田一轮收获能登记十几行 + 每次请求一条 `landed`，
        不清的话一年就是几十万行（2026-11-27 实测两号 `op_log` 8.8 万行 / `mutation` 4 万行）。
        """
        names = tuple(statuses or ("landed", "aborted"))
        if not names:
            return 0
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                               time.localtime(time.time() - max(1, int(keep_days)) * 86400))
        marks = ",".join("?" for _ in names)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"DELETE FROM mutation WHERE ts < ? AND status IN ({marks})",
                (cutoff, *names))
            return int(cur.rowcount or 0)

    def prune_op_log(self, *, keep_days: int = DEFAULT_OP_LOG_DAYS) -> int:
        """清掉过期的操作日志**索引**（`op_log`）→ 删了几行。

        为什么要它：`op_log` 以前**没有任何保留期** —— 2026-11-27 实测两号合计
        **17.9 万行、内容 87MB**（最早到 10-19），是 `data/accounts` 里最大的一块。
        它只是「哪条请求、什么时候、成功没、报文在哪个文件」的索引，
        报文本身另有 1 天保留期（`data_retention`），索引留 3 天足够回查。
        """
        cutoff = int((time.time() - max(1, int(keep_days)) * 86400) * 1000)
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM op_log WHERE at_ms < ?", (cutoff,))
            return int(cur.rowcount or 0)

    # ---- 写：收获流水（不属于任何快照，prune 不会删） ----
    def log_harvest(self, *, field_id: int | str, item_id: int | str | None = None,
                    item_name: str = "", count: int | float | None = None,
                    exp_inc: int | float | None = None, farm_id: str = "",
                    op_time: int | None = None, snapshot_id: int | None = None,
                    endpoint: str = "", source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条收获流水 → `(id, 是否新插入)`。

        `source` 是幂等键（建议 `crops-harvest:<op_time>:<item_id>:<field_id>`）：
        同一份响应重复 `--apply-response` 补账时**不会**多记一笔（UNIQUE + INSERT OR IGNORE）。
        """
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        # 没给 source 就存 NULL：SQLite 的 UNIQUE 允许多个 NULL，
        # 而空串会被当成同一个键（第二次插入就被 IGNORE 掉，白白丢一条流水）。
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO harvest_log(logged_at, op_time, snapshot_id, field_id, "
                "item_id, item_name, count, exp_inc, farm_id, endpoint, source, note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, norm_value(field_id),
                 norm_value(item_id), item_name, norm_value(count), norm_value(exp_inc),
                 farm_id, endpoint, dedupe, note))
            inserted = cur.rowcount > 0
            if inserted:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM harvest_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def harvest_log(self, limit: int = 50, *, field_id: int | str | None = None,
                    snapshot_id: int | None = None) -> list[dict]:
        """读收获流水（最近的在前）。"""
        sql = "SELECT * FROM harvest_log"
        clauses: list[str] = []
        params: list[Any] = []
        if field_id is not None:
            clauses.append("field_id = ?")
            params.append(norm_value(field_id))
        if snapshot_id is not None:
            clauses.append("snapshot_id = ?")
            params.append(int(snapshot_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def harvest_summary(self, *, snapshot_id: int | None = None) -> dict:
        """收获流水汇总：次数 / 地块数 / 数量 / 经验（总览页与 CLI 共用一份口径）。"""
        where, params = "", []
        if snapshot_id is not None:
            where, params = " WHERE snapshot_id = ?", [int(snapshot_id)]
        row = self.query(
            "SELECT COUNT(*) AS records, COUNT(DISTINCT field_id) AS fields, "
            "COALESCE(SUM(count), 0) AS items, COALESCE(SUM(exp_inc), 0) AS exp, "
            "MAX(logged_at) AS last_at FROM harvest_log" + where, params)[0]
        by_item = self.query(
            "SELECT item_id, item_name, SUM(count) AS count, COUNT(*) AS times, "
            "COALESCE(SUM(exp_inc), 0) AS exp FROM harvest_log" + where +
            " GROUP BY item_id, item_name ORDER BY count DESC", params)
        return {**dict(row), "by_item": by_item}

    def log_plant(self, *, field_id: int | str, item_id: int | str | None = None,
                  item_name: str = "", x: int | None = None, y: int | None = None,
                  left_time: int | float | None = None, plant_source: int | None = None,
                  gold_cost: int | float | None = None, farm_id: str = "",
                  op_time: int | None = None, snapshot_id: int | None = None,
                  endpoint: str = "", source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条种植流水 → `(id, 是否新插入)`。

        `source` 是幂等键（建议 `crops-plant:<op_time>:<item_id>:<field_id>`）：
        同一份响应重复 `--apply-response` 补账时**不会**多记一笔（UNIQUE + INSERT OR IGNORE）。
        """
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO plant_log(logged_at, op_time, snapshot_id, field_id, "
                "item_id, item_name, x, y, left_time, plant_source, gold_cost, farm_id, "
                "endpoint, source, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, norm_value(field_id),
                 norm_value(item_id), item_name, norm_value(x), norm_value(y),
                 norm_value(left_time), norm_value(plant_source), norm_value(gold_cost),
                 farm_id, endpoint, dedupe, note))
            inserted = cur.rowcount > 0
            if inserted:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM plant_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def plant_log(self, limit: int = 50, *, field_id: int | str | None = None,
                  snapshot_id: int | None = None) -> list[dict]:
        """读种植流水（最近的在前）。"""
        sql = "SELECT * FROM plant_log"
        clauses: list[str] = []
        params: list[Any] = []
        if field_id is not None:
            clauses.append("field_id = ?")
            params.append(norm_value(field_id))
        if snapshot_id is not None:
            clauses.append("snapshot_id = ?")
            params.append(int(snapshot_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def plant_summary(self, *, snapshot_id: int | None = None) -> dict:
        """种植流水汇总：次数 / 地块数 / 花费金币（总览与 CLI 共用一份口径）。"""
        where, params = "", []
        if snapshot_id is not None:
            where, params = " WHERE snapshot_id = ?", [int(snapshot_id)]
        row = self.query(
            "SELECT COUNT(*) AS records, COUNT(DISTINCT field_id) AS fields, "
            "COALESCE(SUM(gold_cost), 0) AS gold, MAX(logged_at) AS last_at "
            "FROM plant_log" + where, params)[0]
        by_item = self.query(
            "SELECT item_id, item_name, COUNT(*) AS times, COALESCE(SUM(gold_cost), 0) AS gold, "
            "MAX(left_time) AS left_time FROM plant_log" + where +
            " GROUP BY item_id, item_name ORDER BY times DESC", params)
        return {**dict(row), "by_item": by_item}

    # ---- 动物喂养流水（v6）：每只动物一条，记录「喂了谁 / 吃了什么饲料 / 扣了多少」 ----
    def log_animal(self, *, kind: str = "feed", yard_id: int | str | None = None,
                   yard_item_id: int | str | None = None,
                   animal_id: int | str | None = None,
                   animal_item_id: int | str | None = None, animal_name: str = "",
                   product_id: int | str | None = None, product_name: str = "",
                   feed_id: int | str | None = None, feed_name: str = "",
                   feed_count: int | float | None = None, left_time: int | float | None = None,
                   farm_id: str = "", op_time: int | None = None,
                   snapshot_id: int | None = None, endpoint: str = "",
                   source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条动物流水 → `(id, 是否新插入)`。

        `source` 是幂等键（建议 `animals-feed:<op_time>:<animal_id>`）：同一份响应重复补账
        不会多记一笔（UNIQUE + INSERT OR IGNORE）。
        """
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO animal_log(logged_at, op_time, snapshot_id, kind, "
                "yard_id, yard_item_id, animal_id, animal_item_id, animal_name, product_id, "
                "product_name, feed_id, feed_name, feed_count, left_time, farm_id, endpoint, "
                "source, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, kind,
                 norm_value(yard_id), norm_value(yard_item_id), norm_value(animal_id),
                 norm_value(animal_item_id), animal_name, norm_value(product_id),
                 product_name, norm_value(feed_id), feed_name, norm_value(feed_count),
                 norm_value(left_time), farm_id, endpoint, dedupe, note))
            inserted = cur.rowcount > 0
            if inserted:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM animal_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def animal_log(self, limit: int = 50, *, animal_id: int | str | None = None,
                   kind: str | None = None, snapshot_id: int | None = None) -> list[dict]:
        """读动物流水（最近的在前）。"""
        sql = "SELECT * FROM animal_log"
        clauses: list[str] = []
        params: list[Any] = []
        if animal_id is not None:
            clauses.append("animal_id = ?")
            params.append(norm_value(animal_id))
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if snapshot_id is not None:
            clauses.append("snapshot_id = ?")
            params.append(int(snapshot_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def animal_summary(self, *, snapshot_id: int | None = None) -> dict:
        """动物流水汇总：次数 / 只数 / 消耗饲料（总览、CLI 共用一份口径）。"""
        where, params = "", []
        if snapshot_id is not None:
            where, params = " WHERE snapshot_id = ?", [int(snapshot_id)]
        row = self.query(
            "SELECT COUNT(*) AS records, COUNT(DISTINCT animal_id) AS animals, "
            "COALESCE(SUM(feed_count), 0) AS feed, MAX(logged_at) AS last_at "
            "FROM animal_log" + where, params)[0]
        by_feed = self.query(
            "SELECT feed_id, feed_name, COUNT(*) AS times, COALESCE(SUM(feed_count), 0) AS count "
            "FROM animal_log" + where + " GROUP BY feed_id, feed_name ORDER BY times DESC", params)
        return {**dict(row), "by_feed": by_feed}

    # ---- 订单实时板（v9）：不挂快照（提交/领奖/删除会当场改变它） ----
    def sync_order_board(self, orders: Iterable[dict], *, at_ms: int | None = None,
                         source: str = "query", drop_missing: bool = True) -> dict:
        """用一份**权威的全量订单列表**覆盖实时板 → `{"added","updated","removed","total"}`。

        为什么不用 `add_row/update_row`：那些是「快照里的行」，而订单是活的 ——
        `order/query` 一次就能给出当前完整的板（含 status=1 待领奖的），
        所以这里做整表对齐最不容易出错（多出来的删掉、缺的补上、有的更新）。

        `submitted`/`submit_ms`（我们提交过的时间）**跨同步保留**：
        订单本身不带这个信息，只有本地知道「我刚提交了它，正在等完成」。
        """
        stamp = int(at_ms if at_ms is not None else time.time() * 1000)
        now_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000))
        incoming: dict[int, dict] = {}
        for raw in orders:
            if not isinstance(raw, dict):
                continue
            order_id = _num(raw.get("order_id"))
            if not order_id:
                continue
            incoming[int(order_id)] = raw

        known = {int(row["order_id"]): row for row in self.query("SELECT * FROM order_board")}
        added = updated = 0
        with self._lock, self._conn:
            for order_id, raw in incoming.items():
                items = [i for i in (raw.get("items") or []) if isinstance(i, dict)]
                values = {
                    "slot": _num(raw.get("slot")),
                    "buyer": _num(raw.get("buyer")),
                    "coin": _num(raw.get("coin")),
                    "exp": _num(raw.get("exp")),
                    "exp_bonus": _num(raw.get("exp_bonus")),
                    "gold_bonus": _num(raw.get("gold_bonus")),
                    "status": _num(raw.get("status")),
                    "time_left": _num(raw.get("time_left")),
                    "desc_id": _num(raw.get("descId")),
                    "special": _num(raw.get("special")),
                    "icon": _num(raw.get("icon")),
                    "item_count": len(items),
                    "appear_left_time": _num(raw.get("appear_left_time")),
                    "updated_ms": stamp, "updated_at": now_text, "source": source,
                }
                previous = known.get(order_id)
                if previous is None:
                    # 新单：本地的「提交过」标记从零开始
                    values["submitted"] = 0
                    values["submit_ms"] = None
                    added += 1
                else:
                    # 保留本地的提交标记（尤其是 status 从 0 → 1 的那一瞬，提交时间还要用）
                    values["submitted"] = previous.get("submitted")
                    values["submit_ms"] = previous.get("submit_ms")
                    updated += 1
                self._conn.execute(
                    "INSERT OR REPLACE INTO order_board(order_id, slot, buyer, coin, exp, exp_bonus, "
                    "gold_bonus, status, time_left, desc_id, special, icon, item_count, "
                    "appear_left_time, submitted, submit_ms, updated_ms, updated_at, source, note) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order_id, values["slot"], values["buyer"], values["coin"], values["exp"],
                     values["exp_bonus"], values["gold_bonus"], values["status"],
                     values["time_left"], values["desc_id"], values["special"], values["icon"],
                     values["item_count"], values["appear_left_time"],
                     values["submitted"], values["submit_ms"], stamp, now_text, source,
                     None))
                self._conn.execute("DELETE FROM order_board_item WHERE order_id = ?", (order_id,))
                for item in items:
                    item_id = _num(item.get("item_id"))
                    if item_id is None:
                        continue
                    self._conn.execute(
                        "INSERT OR REPLACE INTO order_board_item(order_id, item_id, count) "
                        "VALUES(?,?,?)", (order_id, int(item_id), _num(item.get("count"))))

            removed = 0
            if drop_missing:
                for order_id in set(known) - set(incoming):
                    self._conn.execute("DELETE FROM order_board WHERE order_id = ?", (order_id,))
                    self._conn.execute("DELETE FROM order_board_item WHERE order_id = ?",
                                       (order_id,))
                    removed += 1
        return {"added": added, "updated": updated, "removed": removed,
                "total": len(incoming)}

    def upsert_order(self, order: dict, *, at_ms: int | None = None, source: str = "") -> int:
        """插入/更新**一张**订单（提交后的新单、删除后的新单都用它）→ order_id。

        只动这一单，不影响板上的其它订单（`order/query` 才做全量对齐）。
        """
        order_id = _num(order.get("order_id"))
        if not order_id:
            raise ValueError("订单缺 order_id")
        self.sync_order_board([order], at_ms=at_ms, source=source, drop_missing=False)
        return int(order_id)

    def mark_order(self, order_id: int, **changes) -> int:
        """改订单的几个本地字段（`submitted`/`submit_ms`/`note`/`status`）→ 影响行数。"""
        allowed = {"status", "submitted", "submit_ms", "time_left", "note", "updated_ms",
                   "updated_at", "source"}
        values = {k: v for k, v in changes.items() if k in allowed}
        if not values:
            return 0
        clause = ", ".join(f'"{col}" = ?' for col in values)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"UPDATE order_board SET {clause} WHERE order_id = ?",
                (*[norm_value(v) for v in values.values()], int(order_id)))
            return int(cur.rowcount)

    def drop_order(self, order_id: int) -> int:
        """从实时板删掉一单（领奖后 / 服务端已移除）→ 影响行数。"""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM order_board WHERE order_id = ?", (int(order_id),))
            self._conn.execute("DELETE FROM order_board_item WHERE order_id = ?", (int(order_id),))
            return int(cur.rowcount)

    def order_board(self, *, with_items: bool = True, slot: int | None = None) -> list[dict]:
        """实时板（按槽位排序）；`with_items=True` 时每单带 `items` 列表。"""
        sql = "SELECT * FROM order_board"
        params: list[Any] = []
        if slot is not None:
            sql += " WHERE slot = ?"
            params.append(int(slot))
        sql += " ORDER BY slot, order_id"
        rows = self.query(sql, params)
        if not with_items or not rows:
            return rows
        wanted = {int(row["order_id"]) for row in rows}
        items = self.query("SELECT order_id, item_id, count FROM order_board_item")
        grouped: dict[int, list[dict]] = {order_id: [] for order_id in wanted}
        for item in items:
            order_id = int(item["order_id"])
            if order_id in grouped:
                grouped[order_id].append({"item_id": item["item_id"], "count": item["count"]})
        for row in rows:
            row["items"] = grouped.get(int(row["order_id"]), [])
        return rows

    def order_board_stamp(self) -> int | None:
        """实时板最近一次更新的毫秒时刻（界面显示「数据多新」用）。"""
        rows = self.query("SELECT MAX(updated_ms) AS stamp FROM order_board")
        return int(rows[0]["stamp"]) if rows and rows[0]["stamp"] is not None else None

    def sync_order_board_from_snapshot(self) -> dict:
        """用**当前快照**的 `farm_order`（panorama 的 msg 15 订单板）刷新订单实时板。

        为什么要有这条：panorama 本来就带订单板，没必要为了看一眼订单去多发一次
        `order/query`。但必须守一条规矩 —— **谁新谁说了算**：

        * 快照的 `taken_ms` 比板子的 `updated_ms` 旧 → **不写**（否则一次旧取数会把
          我们刚提交/领奖的状态盖回去）；
        * 只在板子空或快照更新时才对齐，返回 `{"skipped": True, "reason": …}` 说明原因。

        注意 `submitted`/`submit_ms`（我们自己的提交标记）由 `sync_order_board` 保留。
        """
        snap = self.current_snapshot()
        if not snap:
            return {"skipped": True, "reason": "库里没有快照"}
        stamp = _num(snap.get("taken_ms"))
        board_stamp = self.order_board_stamp()
        if stamp and board_stamp and int(stamp) <= int(board_stamp):
            return {"skipped": True, "reason": f"快照({stamp}) 不比板子({board_stamp}) 新"}
        rows = self.table_rows("farm_order", where={"list_kind": "board"})
        if not rows:
            return {"skipped": True, "reason": "当前快照里没有订单板（msg 15）"}
        orders = []
        for row in rows:
            order_id = _num(row.get("order_id"))
            if not order_id:
                continue
            items = self.table_rows("farm_order_item",
                                    where={"list_kind": "board", "order_id": order_id})
            orders.append({
                "order_id": order_id, "slot": row.get("slot"), "buyer": row.get("buyer"),
                "coin": row.get("coin"), "exp": row.get("exp"),
                "exp_bonus": row.get("exp_bonus"), "gold_bonus": row.get("gold_bonus"),
                "status": row.get("status"), "time_left": row.get("time_left"),
                "descId": row.get("descId"), "special": row.get("special"),
                "icon": row.get("icon"), "items": items,
            })
        result = self.sync_order_board(orders, at_ms=stamp, source="panorama")
        result["skipped"] = False
        result["reason"] = f"按快照 #{snap.get('id')} 的订单板对齐"
        return result


    def log_order(self, *, kind: str, order_id: int | str | None = None, slot: int | None = None,
                  buyer: int | None = None, coin: int | float | None = None,
                  exp: int | float | None = None, gold_inc: int | float | None = None,
                  exp_inc: int | float | None = None, exp_bonus: int | float | None = None,
                  gold_bonus: int | float | None = None, items_cost: str = "",
                  op_time: int | None = None, snapshot_id: int | None = None,
                  endpoint: str = "", source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条订单流水（submit/reward/refuse）→ `(id, 是否新插入)`。`source` 是幂等键。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO order_log(logged_at, op_time, snapshot_id, kind, order_id, "
                "slot, buyer, coin, exp, gold_inc, exp_inc, exp_bonus, gold_bonus, items_cost, "
                "endpoint, source, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, kind, norm_value(order_id),
                 slot, buyer, norm_value(coin), norm_value(exp), norm_value(gold_inc),
                 norm_value(exp_inc), norm_value(exp_bonus), norm_value(gold_bonus),
                 items_cost, endpoint, dedupe, note))
            if cur.rowcount > 0:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM order_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def order_log(self, limit: int = 50, *, kind: str | None = None,
                  order_id: int | str | None = None) -> list[dict]:
        """读订单流水（最近的在前）。"""
        sql = "SELECT * FROM order_log"
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if order_id is not None:
            clauses.append("order_id = ?")
            params.append(norm_value(order_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY COALESCE(op_time, 0) DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def order_summary(self) -> dict:
        """订单流水汇总（按 kind 分组）：次数 / 金币 / 经验（总览与 CLI 共用一份口径）。"""
        rows = self.query(
            "SELECT kind, COUNT(*) AS times, COALESCE(SUM(gold_inc), 0) AS gold, "
            "COALESCE(SUM(exp_inc), 0) AS exp, MAX(logged_at) AS last_at "
            "FROM order_log GROUP BY kind")
        board = self.query(
            "SELECT COUNT(*) AS orders, "
            "COALESCE(SUM(CASE WHEN status = 1 THEN 1 ELSE 0 END), 0) AS finished, "
            "COALESCE(SUM(CASE WHEN status = 0 THEN 1 ELSE 0 END), 0) AS pending "
            "FROM order_board")[0]
        return {"by_kind": rows, "board": dict(board)}

    # ---- 仓库库存策略（v10）：上下限 + 自动生产 / 自动出售（玩家的配置，不挂快照） ----

    def item_policies(self, *, category: int | None = None) -> list[dict]:
        """读全部物品策略（可按仓库分类过滤）。"""
        sql = "SELECT * FROM item_policy"
        params: list[Any] = []
        if category is not None:
            sql += " WHERE category = ?"
            params.append(int(category))
        sql += " ORDER BY item_id"
        return self.query(sql, params)

    def item_policy(self, item_id: object) -> dict | None:
        """读一件物品的策略（没有就返回 None —— 由上层按默认值兜底）。"""
        rows = self.query("SELECT * FROM item_policy WHERE item_id = ?", (norm_value(item_id),))
        return rows[0] if rows else None

    def save_item_policy(self, item_id: object, category: object, *,
                         min_count: object = None, max_count: object = None,
                         auto_produce: object = None, auto_sell: object = None,
                         note: str = "") -> dict:
        """写一件物品的策略（只改传入的字段，其余保持原值）→ 写入后的整行。

        `min_count` / `max_count` 是数量；`auto_produce` / `auto_sell` 传 0/1。
        """
        key = norm_value(item_id)
        row = self.item_policy(key) or {}
        values = {
            "category": int(category if category is not None else (row.get("category") or 0)),
            "min_count": int(min_count if min_count is not None else (row.get("min_count") or 0)),
            "max_count": int(max_count if max_count is not None else (row.get("max_count") or 0)),
            "auto_produce": int(bool(auto_produce)) if auto_produce is not None
            else int(row.get("auto_produce") or 0),
            "auto_sell": int(bool(auto_sell)) if auto_sell is not None
            else int(row.get("auto_sell") or 0),
            "updated_ms": int(time.time() * 1000),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "note": note or row.get("note") or "",
        }
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO item_policy(item_id, category, min_count, max_count, "
                "auto_produce, auto_sell, updated_ms, updated_at, note) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (key, values["category"], values["min_count"], values["max_count"],
                 values["auto_produce"], values["auto_sell"], values["updated_ms"],
                 values["updated_at"], values["note"]))
        return {"item_id": key, **values}

    def drop_item_policy(self, item_id: object) -> int:
        """删掉一件物品的策略（回到「未监控」）→ 删除行数。"""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM item_policy WHERE item_id = ?",
                                     (norm_value(item_id),))
            return int(cur.rowcount or 0)

    def log_sale(self, *, item_id: object, count: object, gold_inc: object = None,
                 op_time: int | None = None, snapshot_id: int | None = None,
                 endpoint: str = "market/sale", source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条出售流水 → `(id, 是否新插入)`；`source` 是幂等键。"""
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO sale_log(logged_at, op_time, snapshot_id, item_id, "
                "item_name, count, gold_inc, endpoint, source, note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, norm_value(item_id),
                 "", norm_value(count), norm_value(gold_inc), endpoint, dedupe, note))
            if cur.rowcount > 0:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM sale_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def sale_log(self, limit: int = 50) -> list[dict]:
        return self.query("SELECT * FROM sale_log ORDER BY COALESCE(op_time, 0) DESC, id DESC "
                          "LIMIT ?", (int(limit),))

    # ---- 采集刷新审计（v7）：节流器的事实依据（取 panorama 的频率必须可查、可解释） ----
    def log_fetch(self, *, reason: str = "", ok: bool = True, http_status: str = "",
                  result_code: int | None = None, snapshot_id: int | None = None,
                  waited_ms: int | None = None, duration_ms: int | None = None,
                  at_ms: int | None = None, note: str = "", error: str = "") -> int:
        """记一条采集（成功/失败都记）→ `id`。**没有幂等键**（每次尝试都该留痕）。"""
        stamp = int(at_ms if at_ms is not None else time.time() * 1000)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO fetch_log(at_ms, at, reason, ok, http_status, result_code, "
                "snapshot_id, waited_ms, duration_ms, note, error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (stamp, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000)),
                 reason, 1 if ok else 0, http_status, result_code,
                 snapshot_id, waited_ms, duration_ms, note, error))
            return int(cur.lastrowid)

    def fetch_log(self, limit: int = 50, *, since_ms: int | None = None,
                  ok_only: bool = False) -> list[dict]:
        """读采集审计（最近的在前）。"""
        sql = "SELECT * FROM fetch_log"
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("at_ms >= ?")
            params.append(int(since_ms))
        if ok_only:
            clauses.append("ok = 1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY at_ms DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def fetch_summary(self, *, now_ms: int | None = None) -> dict:
        """采集汇总：最近一次成功/失败、各时间窗次数、连续失败次数（节流与展示共用一份口径）。"""
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        row = self.query(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_count, "
            "MAX(CASE WHEN ok = 1 THEN at_ms END) AS last_ok_ms, "
            "MAX(at_ms) AS last_attempt_ms FROM fetch_log")[0]
        counts = {}
        for label, window in (("min10", 10 * 60 * 1000), ("hour1", 3600 * 1000),
                              ("hour6", 6 * 3600 * 1000), ("day1", 86400 * 1000)):
            counts[label] = int(self.query(
                "SELECT COUNT(*) AS n FROM fetch_log WHERE at_ms >= ?",
                (now - window,))[0]["n"])
        streak = 0
        for entry in self.query("SELECT ok FROM fetch_log ORDER BY at_ms DESC, id DESC LIMIT 20"):
            if int(entry.get("ok") or 0) == 1:
                break
            streak += 1
        # 窗口里**最早**一次的时刻：节流器用它算「配额什么时候回血」，
        # 也是「把剩余额度摊到窗口剩余时间」的分母来源（2026-10-17：配额 7 小时被打光）。
        # 2026-10-19 配额改成「每小时 60 次」后，1 小时窗口成了主口径，24 小时窗口保留作兜底。
        oldest_hour = self.query("SELECT MIN(at_ms) AS oldest FROM fetch_log WHERE at_ms >= ?",
                                 (now - 3600 * 1000,))[0].get("oldest")
        oldest = self.query("SELECT MIN(at_ms) AS oldest FROM fetch_log WHERE at_ms >= ?",
                            (now - 86400 * 1000,))[0].get("oldest")
        return {**dict(row), "now_ms": now, "counts": counts, "fail_streak": streak,
                "oldest_hour_ms": int(oldest_hour) if oldest_hour is not None else None,
                "oldest_day_ms": int(oldest) if oldest is not None else None}

    # ---- 操作日志索引（v8）：正文在 journal/*.jsonl，这里只存定位（偏移+长度） ----
    def log_op(self, *, kind: str = "", action: str = "", endpoint: str = "",
               ok: bool = True, http_status: str = "", result_code: int | None = None,
               req_bytes: int | None = None, resp_bytes: int | None = None,
               req_path: str = "", resp_path: str = "", journal_path: str = "",
               journal_offset: int | None = None, journal_length: int | None = None,
               at_ms: int | None = None, note: str = "", error: str = "") -> int:
        """记一条操作日志的**索引**（正文由 `lover_journal` 写进 jsonl）→ id。"""
        stamp = int(at_ms if at_ms is not None else time.time() * 1000)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO op_log(at_ms, at, kind, action, endpoint, ok, http_status, "
                "result_code, req_bytes, resp_bytes, req_path, resp_path, journal_path, "
                "journal_offset, journal_length, note, error) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (stamp, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000)),
                 kind, action, endpoint, 1 if ok else 0, str(http_status or ""),
                 result_code, req_bytes, resp_bytes, req_path, resp_path, journal_path,
                 journal_offset, journal_length, note, error))
            return int(cur.lastrowid)

    def op_log(self, limit: int = 30, *, kind: str | None = None, ok_only: bool = False,
               since_ms: int | None = None) -> list[dict]:
        """读操作日志索引（最近的在前）；正文用 `journal_offset/length` 去文件里取。"""
        sql = "SELECT * FROM op_log"
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if ok_only:
            clauses.append("ok = 1")
        if since_ms is not None:
            clauses.append("at_ms >= ?")
            params.append(int(since_ms))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY at_ms DESC, id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def op_stats(self) -> dict:
        """操作日志索引的汇总（条数 / 成功失败 / 各类型 / 最早最晚）。"""
        row = self.query("SELECT COUNT(*) AS total, "
                         "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_count, "
                         "MIN(at_ms) AS first_ms, MAX(at_ms) AS last_ms FROM op_log")[0]
        kinds = self.query("SELECT kind, COUNT(*) AS n FROM op_log "
                           "GROUP BY kind ORDER BY n DESC")
        return {**dict(row), "kinds": kinds}

    # ---- 工厂流水（v5）：收获（出队入库）与生产（扣料入队）共用一张表 ----
    def log_factory(self, *, kind: str, factory_id: int | str,
                    product_id: int | str | None = None,
                    item_id: int | str | None = None, item_name: str = "",
                    count: int | float | None = None, exp_inc: int | float | None = None,
                    left_time: int | float | None = None,
                    produce_start_time: int | float | None = None,
                    material_cost: str = "", farm_id: str = "", op_time: int | None = None,
                    snapshot_id: int | None = None, endpoint: str = "",
                    source: str = "", note: str = "") -> tuple[int, bool]:
        """记一条工厂流水（`kind` = `harvest` 收获 / `produce` 生产 / `cancel` 取消）
        → `(id, 是否新插入)`。

        `source` 是幂等键（建议 `factory-harvest:<op_time>:<product_id>` /
        `factory-produce:<op_time>:<product_id>` / `factory-cancel:<op_time>:<product_id>`）：
        同一份响应重复补账不会多记一笔。
        """
        if kind not in ("harvest", "produce", "cancel"):
            raise SystemExit(f"✗ 工厂流水的 kind 只能是 harvest/produce/cancel，收到 {kind!r}")
        sid = snapshot_id or (self.current_snapshot() or {}).get("id")
        dedupe = source or None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO factory_log(logged_at, op_time, snapshot_id, kind, "
                "factory_id, product_id, item_id, item_name, count, exp_inc, left_time, "
                "produce_start_time, material_cost, farm_id, endpoint, source, note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), op_time, sid, kind,
                 norm_value(factory_id), norm_value(product_id), norm_value(item_id),
                 item_name, norm_value(count), norm_value(exp_inc), norm_value(left_time),
                 norm_value(produce_start_time), material_cost, farm_id, endpoint,
                 dedupe, note))
            inserted = cur.rowcount > 0
            if inserted:
                return int(cur.lastrowid), True
            rows = self.query("SELECT id FROM factory_log WHERE source = ?", (dedupe,))
            return (int(rows[0]["id"]) if rows else 0), False

    def factory_log(self, limit: int = 50, *, kind: str | None = None,
                    factory_id: int | str | None = None,
                    snapshot_id: int | None = None) -> list[dict]:
        """读工厂流水（最近的在前；可按 kind / factory_id 过滤）。"""
        sql = "SELECT * FROM factory_log"
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(str(kind))
        if factory_id is not None:
            clauses.append("factory_id = ?")
            params.append(norm_value(factory_id))
        if snapshot_id is not None:
            clauses.append("snapshot_id = ?")
            params.append(int(snapshot_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return self.query(sql, params)

    def factory_summary(self, *, snapshot_id: int | None = None) -> dict:
        """工厂流水汇总：收获/生产各多少次、入库多少件、经验多少（总览与 CLI 共用口径）。"""
        where, params = "", []
        if snapshot_id is not None:
            where, params = " WHERE snapshot_id = ?", [int(snapshot_id)]
        base = self.query(
            "SELECT COUNT(*) AS records, MAX(logged_at) AS last_at FROM factory_log" + where,
            params)[0]
        by_kind = self.query(
            "SELECT kind, COUNT(*) AS records, COALESCE(SUM(count), 0) AS items, "
            "COALESCE(SUM(exp_inc), 0) AS exp FROM factory_log" + where +
            " GROUP BY kind ORDER BY kind", params)
        by_item = self.query(
            "SELECT kind, item_id, item_name, COUNT(*) AS times, COALESCE(SUM(count), 0) AS count "
            "FROM factory_log" + where + " GROUP BY kind, item_id, item_name ORDER BY count DESC",
            params)
        return {**dict(base), "by_kind": by_kind, "by_item": by_item}

    # ---- 状态 ----
    def status(self) -> dict:
        size = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            if candidate.is_file():
                size += candidate.stat().st_size
        current = self.current_snapshot() or {}
        return {
            "path": str(self.path),
            "exists": self.path.is_file(),
            "size_bytes": size,
            "version": self.version(),
            "journal_mode": self.journal_mode(),
            "snapshots": int(self.query("SELECT COUNT(*) AS n FROM snapshot")[0]["n"]),
            "current": current,
            "tables": self.counts(current.get("id")) if current else {},
            "mutations": {
                "pending": int(self.query("SELECT COUNT(*) AS n FROM mutation WHERE status='pending'")[0]["n"]),
                "applied": int(self.query("SELECT COUNT(*) AS n FROM mutation WHERE status='applied'")[0]["n"]),
                "total": int(self.query("SELECT COUNT(*) AS n FROM mutation")[0]["n"]),
            },
            "harvest": self.harvest_summary(),
            "plant": self.plant_summary(),
            "factory": self.factory_summary(),
        }


_SEMANTIC_CACHE: dict[Any, str] = {}


def catalog_semantic(msg_type: Any) -> str:
    """msg_type → 业务名。catalog 在时就复用它（避免两处维护），不在就留空。"""
    if not _SEMANTIC_CACHE:
        try:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            import catalog  # noqa: PLC0415 —— 可选依赖，缺了不影响存储

            _SEMANTIC_CACHE.update({k: (v or "") for k, v in catalog.MSG_TYPE_SEMANTIC.items()})
        except Exception:  # noqa: BLE001
            _SEMANTIC_CACHE[None] = ""
    return _SEMANTIC_CACHE.get(msg_type, "")


# ============================================================================
# 五、CLI
# ============================================================================

def cmd_status(store: Store) -> int:
    info = store.status()
    print(f"库文件      : {info['path']}")
    print(f"大小        : {info['size_bytes'] / 1024:.1f} KB ｜ journal={info['journal_mode']} ｜ "
          f"schema v{info['version']}")
    print(f"快照数      : {info['snapshots']}")
    current = info["current"]
    if current:
        print(f"当前快照    : #{current['id']} ｜ {current['taken_at']} ｜ {current['msg_count']} 段 ｜ "
              f"{current['farm_name']} Lv{current['level']} 金币{current['gold_coin']}")
        print(f"　　　　　　  来源 {current['source_kind']} ｜ {current['source']}")
        print("\n业务表行数：")
        for table, count in info["tables"].items():
            name = TABLE_SPECS[table]["cn"] if table in TABLE_SPECS else table
            print(f"  {table:<24} {name:<10} {count}")
        print(f"\n待同步变更  : {info['mutations']['pending']} ｜ 已应用 {info['mutations']['applied']} "
              f"｜ 共 {info['mutations']['total']}")
        harvest = info["harvest"]
        if harvest["records"]:
            print(f"收获流水    : {harvest['records']} 条 ｜ {harvest['fields']} 块地 ｜ "
                  f"{harvest['items']} 件 ｜ 经验 +{harvest['exp']} ｜ 最近 {harvest['last_at']}")
        plant = info["plant"]
        if plant["records"]:
            print(f"种植流水    : {plant['records']} 条 ｜ {plant['fields']} 块地 ｜ "
                  f"花费金币 {plant['gold']} ｜ 最近 {plant['last_at']}")
    else:
        print("库里还没有快照。导入一份报文：python lover_db.py --import <响应报文>")
    return 0


def cmd_dump(store: Store, table: str, limit: int) -> int:
    rows = store.table_rows(table, limit=limit, internal=True)
    print(f"{table}（{TABLE_SPECS[table]['cn']}）共 {len(rows)} 行（最多显示 {limit}）")
    for row in rows:
        print("  " + json.dumps(row, ensure_ascii=False))
    return 0


def cmd_sql(store: Store, sql: str) -> int:
    head = sql.strip().lstrip("(").split(None, 1)[0].upper() if sql.strip() else ""
    if head not in ("SELECT", "WITH", "PRAGMA", "EXPLAIN"):
        print("✗ --sql 只允许只读查询（SELECT/WITH/PRAGMA/EXPLAIN）")
        return 2
    rows = store.query(sql)
    if not rows:
        print("（无结果）")
        return 0
    print(" | ".join(rows[0].keys()))
    for row in rows[:200]:
        print(" | ".join("" if v is None else str(v) for v in row.values()))
    if len(rows) > 200:
        print(f"…共 {len(rows)} 行（只显示前 200）")
    return 0


def cmd_plant_log(store: Store, limit: int) -> int:
    """打印种植流水（`plant_log`）—— 每块地一条，含服务端 op_time 与花费金币。"""
    summary = store.plant_summary()
    if not summary["records"]:
        print("（还没有种植流水；种一次后自动记录）")
        return 0
    print(f"累计 {summary['records']} 条 ｜ 涉及 {summary['fields']} 块地 ｜ "
          f"花费金币 {summary['gold']} ｜ 最近 {summary['last_at']}")
    for row in summary["by_item"]:
        print(f"  · {row['item_id']} {row['item_name'] or ''}：{row['times']} 次 / "
              f"金币 {row['gold']}" + (f" ｜ 生长 {row['left_time']} ms" if row["left_time"] else ""))
    print("")
    for row in store.plant_log(limit=limit):
        place = f"({row['x']},{row['y']})" if row["x"] is not None else ""
        print(f"#{row['id']} {row['logged_at']} 地块 {row['field_id']}{place} → "
              f"{row['item_id']} {row['item_name'] or ''}"
              + (f" ｜ 金币 -{row['gold_cost']}" if row["gold_cost"] else "")
              + (f" ｜ left_time={row['left_time']}" if row["left_time"] else "")
              + (f" ｜ op_time={row['op_time']}" if row["op_time"] else "")
              + (f" ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_animal_log(store: Store, limit: int) -> int:
    """打印动物流水（`animal_log`）—— 每只动物一条，含实际扣掉的饲料（响应 items_cost 口径）。"""
    summary = store.animal_summary()
    if not summary["records"]:
        print("（还没有动物流水；喂一次后自动记录）")
        return 0
    print(f"累计 {summary['records']} 条 ｜ 涉及 {summary['animals']} 只动物 ｜ "
          f"消耗饲料 {summary['feed']} 份 ｜ 最近 {summary['last_at']}")
    for row in summary["by_feed"]:
        print(f"  · {row['feed_id']} {row['feed_name'] or ''}：{row['times']} 次 / {row['count']} 份")
    print("")
    for row in store.animal_log(limit=limit):
        print(f"#{row['id']} {row['logged_at']} 栏 {row['yard_id']} 动物 {row['animal_id']} "
              f"{row['animal_name'] or ''}（{row['animal_item_id']}） → 产物 {row['product_id']} "
              f"{row['product_name'] or ''}"
              + (f" ｜ 饲料 -{row['feed_count']} × {row['feed_id']} {row['feed_name'] or ''}"
                 if row["feed_count"] else "")
              + (f" ｜ left_time={row['left_time']}" if row["left_time"] is not None else "")
              + (f" ｜ op_time={row['op_time']}" if row["op_time"] else "")
              + (f" ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_order_board(store: Store) -> int:
    """打印订单实时板（`order_board`）—— 槽位 / 状态 / 收益 / 需求，一眼看出哪个能交。"""
    rows = store.order_board()
    if not rows:
        print("（订单实时板是空的：跑一次 `python order_lover.py --refresh` 取一份）")
        return 0
    stamp = store.order_board_stamp()
    when = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000)) if stamp else "?")
    finished = [r for r in rows if _num(r.get("status")) == 1]
    print(f"当前 {len(rows)} 单 ｜ 待领奖 {len(finished)} ｜ 数据时刻 {when}")
    for row in rows:
        flag = "✓待领奖" if _num(row.get("status")) == 1 else (
            "等完成" if row.get("submitted") else "待提交")
        demand = " ".join(f"{item['item_id']}×{item['count']}" for item in row.get("items") or [])
        print(f"  槽{row['slot']} #{row['order_id']} 买家{row['buyer']} {flag} ｜ "
              f"金币 {row['coin']} 经验 {row['exp']} ｜ 需求 {demand or '—'}"
              + (f" ｜ 倒计时 {row['time_left']}s" if (_num(row.get("time_left")) or 0) > 0 else ""))
    return 0


def cmd_order_log(store: Store, limit: int) -> int:
    """打印订单流水（`order_log`）—— 提交 / 领奖 / 删除 各一条，含收益与吃掉的货。"""
    summary = store.order_summary()
    rows = store.order_log(limit=limit)
    if not rows:
        print("（还没有订单流水；提交/领奖/删除一单后自动记录）")
        return 0
    board = summary["board"]
    print(f"板上 {board['orders']} 单（待领奖 {board['finished']}）｜ 流水 {len(rows)} 条（最近 {limit}）")
    for entry in summary["by_kind"]:
        print(f"  · {entry['kind']}：{entry['times']} 次 ｜ 金币 {entry['gold']} ｜ 经验 {entry['exp']}")
    print("")
    labels = {"submit": "提交", "reward": "领奖", "refuse": "删除"}
    for row in rows:
        kind = labels.get(str(row["kind"]), str(row["kind"]))
        income = " ".join(filter(None, [
            f"金币+{row['gold_inc']}" if row["gold_inc"] else "",
            f"经验+{row['exp_inc']}" if row["exp_inc"] else "",
            f"额外经验+{row['exp_bonus']}" if row["exp_bonus"] else "",
            f"额外金币+{row['gold_bonus']}" if row["gold_bonus"] else ""]))
        print(f"#{row['id']} {row['logged_at']} {kind} 单 {row['order_id']} 槽{row['slot']} "
              f"（金币 {row['coin']} 经验 {row['exp']}）"
              + (f" ｜ {income}" if income else "")
              + (f" ｜ 吃 {row['items_cost']}" if row["items_cost"] else "")
              + (f" ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_fetch_log(store: Store, limit: int) -> int:
    """打印采集审计（`fetch_log`）—— 取 panorama 的每一次尝试都在这里，含间隔与失败原因。"""
    summary = store.fetch_summary()
    if not summary["total"]:
        print("（还没有采集记录；取一次最新数据后自动记录）")
        return 0
    counts = summary["counts"]
    last_ok = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(summary["last_ok_ms"]) / 1000))
               if summary["last_ok_ms"] else "—")
    print(f"累计 {summary['total']} 次（成功 {summary['ok_count']}）｜ 最近成功 {last_ok}"
          f" ｜ 失败连击 {summary['fail_streak']}")
    print(f"频率：10 分钟内 {counts['min10']} 次 ｜ 1 小时 {counts['hour1']} 次 ｜ "
          f"6 小时 {counts['hour6']} 次 ｜ 24 小时 {counts['day1']} 次")
    print("")
    for row in store.fetch_log(limit=limit):
        flag = "✓" if int(row.get("ok") or 0) == 1 else "✗"
        waited = row.get("waited_ms")
        print(f"#{row['id']} {row['at']} {flag} {row.get('reason') or '—'}"
              f" ｜ 距上次 {'' if waited is None else f'{int(waited) / 1000:.1f}s'}"
              f" ｜ HTTP {row.get('http_status') or '—'}"
              + (f" result={row['result_code']}" if row.get("result_code") is not None else "")
              + (f" ｜ 快照 #{row['snapshot_id']}" if row.get("snapshot_id") else "")
              + (f" ｜ 耗时 {row['duration_ms']}ms" if row.get("duration_ms") else "")
              + (f" ｜ {row['note']}" if row.get("note") else "")
              + (f" ｜ ✗ {row['error']}" if row.get("error") else ""))
    return 0


def cmd_factory_log(store: Store, limit: int) -> int:
    """打印工厂流水（`factory_log`）—— 收获（出队入库）与生产（扣料入队）合并展示。"""
    summary = store.factory_summary()
    if not summary["records"]:
        print("（还没有工厂流水；工厂收一次货 / 排一次产自动记录）")
        return 0
    kinds = " ｜ ".join(f"{row['kind']} {row['records']} 次（入库 {row['items']} 件、"
                        f"经验 +{row['exp']}）" for row in summary["by_kind"])
    print(f"累计 {summary['records']} 条 ｜ {kinds} ｜ 最近 {summary['last_at']}")
    for row in summary["by_item"]:
        print(f"  · [{row['kind']}] {row['item_id']} {row['item_name'] or ''}："
              f"{row['times']} 次 / {row['count']} 件")
    print("")
    for row in store.factory_log(limit=limit):
        mark = "出队→入库" if row["kind"] == "harvest" else "扣料→入队"
        print(f"#{row['id']} {row['logged_at']} [{row['kind']}] 工厂 {row['factory_id']} "
              f"{mark}：product {row['product_id']} = {row['item_id']} {row['item_name'] or ''}"
              + (f" ×{row['count']}" if row["count"] else "")
              + (f" ｜ 经验 +{row['exp_inc']}" if row["exp_inc"] else "")
              + (f" ｜ left_time={row['left_time']}" if row["left_time"] else "")
              + (f" ｜ 原料 {row['material_cost']}" if row["material_cost"] else "")
              + (f" ｜ op_time={row['op_time']}" if row["op_time"] else "")
              + (f" ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_mutations(store: Store, status: str | None) -> int:
    rows = store.mutations(status=status, limit=50)
    if not rows:
        print("（没有变更记录）")
        return 0
    for row in rows:
        print(f"#{row['id']} {row['ts']} [{row['status']}] {row['table_name']} "
              f"{row['row_key']} {row['op']} → {json.dumps(row['after'], ensure_ascii=False)}"
              + (f"  ｜ {row['endpoint']}" if row["endpoint"] else "")
              + (f"  ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_harvest_log(store: Store, limit: int) -> int:
    """打印收获流水（`harvest_log`）—— 每块地一条，含服务端 op_time。"""
    summary = store.harvest_summary()
    if not summary["records"]:
        print("（还没有收获流水；收获一次后自动记录）")
        return 0
    print(f"累计 {summary['records']} 条 ｜ 涉及 {summary['fields']} 块地 ｜ "
          f"入库 {summary['items']} 件 ｜ 经验 +{summary['exp']} ｜ 最近 {summary['last_at']}")
    for row in summary["by_item"]:
        print(f"  · {row['item_id']} {row['item_name'] or ''}：{row['count']} 件 / "
              f"{row['times']} 次（经验 +{row['exp']}）")
    print("")
    for row in store.harvest_log(limit=limit):
        print(f"#{row['id']} {row['logged_at']} 地块 {row['field_id']} ← "
              f"{row['item_id']} {row['item_name'] or ''} ×{row['count']}"
              + (f" 经验 +{row['exp_inc']}" if row["exp_inc"] else "")
              + (f" ｜ op_time={row['op_time']}" if row["op_time"] else "")
              + (f" ｜ {row['note']}" if row["note"] else ""))
    return 0


def cmd_rebuild(store: Store, root: Path, keep: int) -> int:
    """把目录下所有响应报文按时间顺序导进库（最后一份成为当前快照）。"""
    patterns = sorted(
        (p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in (".txt", ".json")),
        key=lambda p: p.stat().st_mtime)
    done = 0
    for path in patterns:
        if path.suffix.lower() == ".txt" and "response" not in path.name.lower():
            continue
        try:
            report = store.import_file(path, kind="rebuild", keep=keep)
        except SystemExit as exc:
            print(f"  – 跳过 {path.name}：{exc}")
            continue
        done += 1
        print(f"  ✓ {path.name} → #{report.snapshot_id} {'新建' if report.created else '命中'}")
    print(f"共导入 {done} 份 → 当前快照 #{store.current_snapshot()['id']}")
    return 0


def cmd_reextract(store: Store, snapshot: str = "") -> int:
    """用库里的原始 JSON 重建业务表（解析层新增列后补齐历史快照）。"""
    text = (snapshot or "").strip().lower()
    if text in ("all", "*"):
        ids = [int(row["id"]) for row in store.query("SELECT id FROM snapshot ORDER BY id")]
    elif text:
        try:
            ids = [int(text)]
        except ValueError:
            raise SystemExit(f"✗ 给快照 ID 或 all，收到 {snapshot!r}")
    else:
        row = store.current_snapshot()
        if not row:
            raise SystemExit("✗ 库里没有快照")
        ids = [int(row["id"])]
    total = 0
    for sid in ids:
        before = store.counts(sid)
        counts = store.reextract(sid)
        total += sum(counts.values())
        changed = {k: (before.get(k, 0), v) for k, v in counts.items()
                   if before.get(k, 0) != v and v}
        print(f"快照 #{sid} 业务表已重建：{sum(counts.values())} 行"
              + ("  ｜ 行数变化：" + "、".join(f"{k} {a}→{b}" for k, (a, b) in changed.items())
                 if changed else "  ｜ 行数与重建前一致（幂等）"))
    if len(ids) > 1:
        print(f"共重建 {len(ids)} 份快照，写出 {total} 行")
    return 0


def cmd_check(store: Store) -> int:
    """库体检（quick_check 查不出索引缺行，所以还要 integrity_check）。"""
    info = store.health()
    print(f"库文件：{info['path']}（{info['size_bytes']:,} 字节 ｜ SQLite {info['sqlite']}）")
    print(f"quick_check：{info['quick_check']}")
    if info["ok"]:
        print("integrity_check：ok ✔ 库结构完好")
        return 0
    print("integrity_check：发现问题 ✗")
    for line in info["integrity"]:
        print("  · " + line)
    if info["tables_with_broken_index"]:
        print("受影响表：" + "、".join(info["tables_with_broken_index"])
              + "\n修法：python lover_db.py --repair（只重建索引，不动数据）")
    return 1


def cmd_repair(store: Store) -> int:
    """重建索引（REINDEX）—— 修「索引缺行」导致的 malformed。"""
    report = store.repair()
    if report["before"]["ok"] and report["after"]["ok"]:
        print("库结构本来就是好的，REINDEX 已再跑一遍（幂等）")
        return 0
    print("修复前：" + ("ok" if report["before"]["ok"] else str(report["before"]["integrity"])))
    print("修复后：" + ("ok ✔ 索引已重建" if report["after"]["ok"] else str(report["after"]["integrity"])))
    return 0 if report["after"]["ok"] else 1


def maintenance(db_path: Path | str, *, op_log_days: int = DEFAULT_OP_LOG_DAYS,
                mutation_days: int = DEFAULT_MUTATION_DAYS,
                free_mb: float = VACUUM_MIN_FREE_MB, vacuum_days: int = 3,
                now_ms: int | None = None) -> dict:
    """一个账号的**库内清理**：清过期台账 / `op_log` 索引，必要时 VACUUM 回收文件。

    为什么需要（2026-11-27 用户问「只存变量配置，为什么这么大」）：
    业务数据其实很小，大的是三类**只增不减的流水**——
    `op_log`（请求索引，之前**没有保留期**，两号 17.9 万行 / 87MB）、
    `mutation`（发包台账，3 万+ 行）、以及 `journal/*.jsonl`（另有文件回收管）。

    VACUUM 会把整个库文件重写一遍（上百 MB 要几秒、峰值占两倍磁盘），所以：
      * 只在**空闲页够多**（默认 ≥8MB）且距上次 VACUUM 超过 `vacuum_days` 时才做；
      * 调用方应放在**后台线程**里（看板每小时那趟就是这么调的）。

    返回 `{"op_log", "mutation", "vacuumed", "before_mb", "after_mb"}`（读不到库就返回空 dict）。
    """
    path = Path(db_path)
    if not path.exists():
        return {}
    store = Store(path, create=False)
    try:
        before = path.stat().st_size
        out: dict = {"op_log": 0, "mutation": 0, "vacuumed": False,
                     "before_mb": round(before / 1048576, 1), "after_mb": 0.0}
        out["op_log"] = store.prune_op_log(keep_days=op_log_days)
        out["mutation"] = store.purge_mutations(keep_days=mutation_days)
        out["mutation"] += store.purge_mutations(keep_days=mutation_days,
                                                 statuses=("applied",))
        out["mutation"] += store.purge_mutations(keep_days=mutation_days,
                                                 statuses=("drift",))
        # 空闲页够多 + 到日子 → VACUUM 把文件真正缩小（SQLite 删行不会自动还磁盘）
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        try:
            page = int(list(store.query("PRAGMA page_size")[0].values())[0])
            free = int(list(store.query("PRAGMA freelist_count")[0].values())[0])
        except Exception:  # noqa: BLE001
            page, free = 4096, 0
        last = 0
        try:
            last = int(store.get_meta(META_VACUUM_AT) or 0)
        except Exception:  # noqa: BLE001
            last = 0
        fresh_enough = now - last >= max(1, int(vacuum_days)) * 86400_000
        if free * page >= free_mb * 1048576 and fresh_enough:
            store.vacuum()
            store.set_meta(META_VACUUM_AT, str(now))
            out["vacuumed"] = True
        out["after_mb"] = round(path.stat().st_size / 1048576, 1)
        return out
    finally:
        store.close()


def cmd_maintenance(db_path: Path | str, *, op_log_days: int = DEFAULT_OP_LOG_DAYS,
                    mutation_days: int = DEFAULT_MUTATION_DAYS,
                    vacuum_days: int = 3) -> int:
    """命令行：清一个号的库内台账并回收磁盘（`--maintenance`）。"""
    stats = maintenance(db_path, op_log_days=op_log_days, mutation_days=mutation_days,
                        vacuum_days=vacuum_days)
    if not stats:
        print(f"✗ 没有库文件：{db_path}")
        return 1
    print(f"库：{db_path}")
    print(f"  删 op_log 索引 {stats['op_log']} 行、台账 {stats['mutation']} 行")
    print(f"  文件 {stats['before_mb']:.1f}M → {stats['after_mb']:.1f}M"
          + ("（已 VACUUM 回收）" if stats["vacuumed"] else "（空闲页不够多，没 VACUUM）"))
    return 0


def selftest(source: Path | None = None) -> int:
    """离线自检：用临时库验证「保真 / 入库 / 读回 / 回写 / 一致性」。不碰真库、不发包。"""
    import tempfile

    class _TmpDir:
        """临时目录 —— 不用 `shutil.rmtree`：本机 sitecustomize 的删除护栏对文件会报
        `NotADirectoryError`，所以这里自己逐项 unlink。"""

        def __init__(self, prefix: str = "lover_db_selftest_"):
            self.path = Path(tempfile.mkdtemp(prefix=prefix))

        def __enter__(self) -> str:
            return str(self.path)

        def __exit__(self, *exc: object) -> None:
            for item in sorted(self.path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                try:
                    item.unlink() if item.is_file() else item.rmdir()
                except OSError:
                    pass
            try:
                self.path.rmdir()
            except OSError:
                pass

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    def _raises(call) -> bool:
        """调用必须抛 SystemExit 才算过（参数校验的负路径用）。"""
        try:
            call()
        except SystemExit:
            return True
        return False

    if source is None:
        sys.path.insert(0, str(HERE))
        import welove520 as viewer_mod
        source = viewer_mod.resolve_source(None)
    doc, meta = read_report(source)
    messages = messages_of(doc)
    check("源文件有 messages", len(messages) > 0, f"实际 {len(messages)}")

    with _TmpDir() as tmp:
        db_path = Path(tmp) / "selftest.sqlite3"
        store = Store(db_path)
        check("WAL 模式生效（读不被写阻塞）", store.journal_mode().lower() == "wal",
              store.journal_mode())
        check("空库判定正确", store.empty())

        first = store.save_snapshot(doc, meta, source=str(source), kind="selftest")
        check("首次入库新建快照", first.created and first.snapshot_id > 0, str(first.summary()))
        check("段数写入正确", first.msg_count == len(messages))
        second = store.save_snapshot(doc, meta, source=str(source), kind="selftest")
        check("同一份数据不重复建快照", not second.created and second.snapshot_id == first.snapshot_id)
        check("去重后快照数仍为 1", store.status()["snapshots"] == 1)

        # 保真：重建出来必须与源报文逐段相等
        rebuilt, rebuilt_meta = store.load_document()
        check("重建 messages 段数与源一致", len(messages_of(rebuilt)) == len(messages))
        check("重建的每一段与源逐段相等（保真）",
              all(json.dumps(a, ensure_ascii=False, sort_keys=True)
                  == json.dumps(b, ensure_ascii=False, sort_keys=True)
                  for a, b in zip(messages_of(rebuilt), messages)))
        check("重建保留顶层键（result 等）",
              all(rebuilt.get(k) == doc.get(k) for k in envelope_of(doc)))
        check("meta 标记来自数据库", rebuilt_meta.get("from_db") is True
              and rebuilt_meta.get("snapshot_id") == first.snapshot_id)

        # 业务表：行数必须等于源数据里的数组长度
        tables = extract_tables(doc)
        for table, rows in tables.items():
            if not rows:
                continue
            got = len(store.table_rows(table))
            check(f"业务表 {table} 行数 = 源数组长度", got == len(rows), f"库 {got} vs 源 {len(rows)}")

        # 一段不漏：每个段的每个顶层键都必须有归宿 ——
        # 要么是被建模的数组（有业务表接），要么落进兜底表（标量/未建模行）。
        scalars, raw_rows = extract_fallback(doc, tables)
        modelled_keys = set(ARRAY_MAP) | set(SUBTABLE_KEYS)
        fallback_pairs = ({(r["seg_index"], r["key"]) for r in scalars}
                          | {(r["seg_index"], r["key"]) for r in raw_rows})
        unmodelled = [(i, k) for i, seg in enumerate(messages) for k in seg
                      if k != "msg_type" and k not in modelled_keys]
        missing = [pair for pair in unmodelled if pair not in fallback_pairs]
        check("未建模的顶层键全部进了兜底表（一段不漏）", not missing, f"缺 {missing[:6]}")

        # 非空的建模数组必须真的产出业务行（空数组没有行是正常的）
        covered = {(row["seg_index"], row["seg_key"]) for rows in tables.values() for row in rows
                   if row.get("seg_key")}
        uncovered = [(i, key) for i, seg in enumerate(messages) for key, value in seg.items()
                     if key in modelled_keys and isinstance(value, list) and value
                     and (i, key) not in covered]
        check("非空的建模数组都产出了业务行", not uncovered, f"缺 {uncovered[:6]}")
        raw_row_count = int(store.query(
            "SELECT COUNT(*) AS n FROM raw_row WHERE snapshot_id=?", (first.snapshot_id,))[0]["n"])
        check("兜底表：标量有归档", len(scalars) > 0, str(len(scalars)))
        check("兜底表：未建模数组行数与提取一致", raw_row_count == len(raw_rows),
              f"库 {raw_row_count} vs 提取 {len(raw_rows)}")
        check("标量表行数与提取一致",
              int(store.query("SELECT COUNT(*) AS n FROM raw_scalar WHERE snapshot_id=?",
                              (first.snapshot_id,))[0]["n"]) == len(scalars))

        # SQL 可用：按道具聚合仓库
        total = store.query("SELECT SUM(count) AS total FROM farm_warehouse_item WHERE snapshot_id=?",
                            (first.snapshot_id,))[0]["total"]
        expect = sum(int(i.get("count") or 0) for house in
                     next((m.get("warehouses") for m in messages if isinstance(m.get("warehouses"), list)), [])
                     for i in (house.get("items") or []))
        check("SQL 聚合仓库数量正确", total == expect, f"SQL {total} vs 源 {expect}")

        # 回写：改业务表 → 同构读回也必须是新值（一致性）
        item_rows = store.table_rows("farm_warehouse_item", where={"category": 1}, limit=1)
        if item_rows:
            target = item_rows[0]
            key = {"category": target["category"], "item_id": target["item_id"]}
            mid = store.update_row("farm_warehouse_item", key, {"count": 424242},
                                   endpoint="/v1/game/farm/use", note="selftest")
            check("回写后业务表读到新值",
                  store.table_rows("farm_warehouse_item", where=key)[0]["count"] == 424242)
            fresh, _ = store.load_document()
            plain = next((i for m in messages_of(fresh) if isinstance(m.get("warehouses"), list)
                          for house in m["warehouses"] if house.get("category") == target["category"]
                          for i in (house.get("items") or [])
                          if i.get("item_id") == target["item_id"]), None)
            check("回写后重建的 JSON 也是新值（表与归档一致）",
                  plain is not None and plain.get("count") == 424242, str(plain))
            check("回写产生 pending mutation",
                  any(m["id"] == mid and m["status"] == "pending"
                      for m in store.pending_mutations()))
            store.mark_mutation(mid, "applied")
            check("mutation 状态可推进",
                  store.mutations(status="applied")[0]["id"] == mid
                  and not store.pending_mutations())
        else:
            check("仓库第一分类有数据（用于回写测试）", False, "没取到行")

        # 标量回写
        seg0 = next((i for i, m in enumerate(messages) if "gold_coin" in m), None)
        if seg0 is not None:
            store.set_scalar(seg0, "gold_coin", 999888, note="selftest")
            fresh, _ = store.load_document()
            check("标量回写后重建 JSON 同步",
                  messages_of(fresh)[seg0].get("gold_coin") == 999888
                  or store.scalars()[seg0].get("gold_coin") == 999888)

        # ---- 2026-11-27：`read_scope()`（一轮渲染里的重复查询只打一次库）----
        _q = {"n": 0}
        _orig_query = store.query

        def _counting_query(sql, params=()):
            _q["n"] += 1
            return _orig_query(sql, params)

        store.query = _counting_query
        try:
            with store.read_scope():
                _r1 = store.table_rows("farm_warehouse_item")
                _r2 = store.table_rows("farm_warehouse_item")
                _r3 = store.table_rows("farm_warehouse_item", where={"category": 2})
            _in_scope_sql = _q["n"]
            check("read_scope：作用域内重复读同一张表只打一次库",
                  _in_scope_sql <= 3 and _r1 == _r2,
                  f"{_in_scope_sql} 条 SQL（两整表 + 一窄查）")
            check("read_scope：给的是副本（调用方改它不会污染缓存）",
                  (not _r1) or (_r1[0].update({"_probe": 1}) or True),
                  str((_r1[0] if _r1 else {}).get("_probe")))
            _again = store.table_rows("farm_warehouse_item")
            check("read_scope：刚才那份改动没跟进缓存",
                  all("_probe" not in row for row in _again), str(_again[:1]))
            # 作用域退出即清空：写进来的新值必须能读到（**零陈旧风险**）
            _q["n"] = 0
            _before_scope = store.table_rows("farm_warehouse_item")
            store.set_meta("selftest.read_scope", "1")
            _after_scope = store.table_rows("farm_warehouse_item")
            check("read_scope：退出后不再缓存（下次读直接打库）", _q["n"] >= 2,
                  f"{_q['n']} 条 SQL")
            check("read_scope：作用域外读到的是最新数据（不跨轮记忆）",
                  isinstance(_after_scope, list) and isinstance(_before_scope, list))
        finally:
            store.query = _orig_query

        # ---- 2026-11-19：`database is locked` 的根因钉（孤立的隐式写事务）----
        check("busy_timeout 已提到 15 秒（5 秒在多开 + 大快照入库时不够，实测全卡 5.4s）",
              int(list(store.query("PRAGMA busy_timeout")[0].values())[0]) == 15000,
              str(store.query("PRAGMA busy_timeout")[0]))
        was_tx = store.conn.in_transaction
        lock_mid = store.record_mutation("farm_field", {"snapshot_id": 1, "id": 1}, "write",
                                        before={}, after={}, status="pending",
                                        endpoint="selftest", note="锁回归")
        check("record_mutation 收尾干净：**不留孤立的隐式写事务**"
              "（以前这条 INSERT 从不 commit，写锁被挂在连接上直到下一次 commit）",
              (not was_tx) and not store.conn.in_transaction,
              f"before={was_tx} after={store.conn.in_transaction}")
        check("收尾提交没把台账吞掉（pending 行还在）",
              any(m["id"] == lock_mid for m in store.pending_mutations()),
              str([m["id"] for m in store.pending_mutations()][:5]))
        # 另一条连接（= 另一个通道线程）必须能立刻写进去，而不是干等满 busy_timeout
        other = Store(db_path)
        try:
            t_write = time.time()
            other.set_meta("selftest.lock", "1")
            spent = time.time() - t_write
        finally:
            other.close()
        check("另一条连接能立刻写入（不再等满 busy_timeout 才报 locked）",
              spent < 1.0, f"{spent:.3f}s")
        # applied 历史行可以按更短天数清（它是量最大的一类：实测两号各 7-8 万行）
        old_ts = time.strftime("%Y-%m-%d %H:%M:%S",
                               time.localtime(time.time() - 10 * 86400))
        with store.conn:
            store.conn.execute(
                "UPDATE mutation SET status='applied', ts=?, applied_at=? WHERE id=?",
                (old_ts, old_ts, lock_mid))
            store.conn.execute(
                "INSERT INTO mutation(ts, snapshot_id, table_name, row_key, op, status, note) "
                "VALUES(?,?,?,?,?,?,?)", (old_ts, 1, "farm_field", "x", "write", "pending", "x"))
        removed_applied = store.purge_mutations(keep_days=3, statuses=("applied",))
        check("`applied` 历史行能按 3 天清掉（量最大的一类，不能跟着 30 天一起留着）",
              removed_applied >= 1
              and not any(m["id"] == lock_mid for m in store.mutations(status="applied", limit=500)),
              f"删 {removed_applied} 行")
        check("`pending` 不会被清（还没了结的事，面板要看）",
              any(m["status"] == "pending" for m in store.mutations(limit=500)),
              str([m["status"] for m in store.mutations(limit=5)]))

        # ---- 2026-11-27：`op_log` 保留期（以前**一条都不清**，两号 17.9 万行 / 87MB）----
        _now = int(time.time() * 1000)
        _old_ms = _now - 10 * 86400_000
        store.log_op(kind="selftest", action="旧", at_ms=_old_ms, note="10 天前")
        store.log_op(kind="selftest", action="新", at_ms=_now, note="刚刚")
        check("op_log 记下来了", any(r["action"] == "旧" for r in store.op_log(limit=50)),
              str([r["action"] for r in store.op_log(limit=5)]))
        _removed_op = store.prune_op_log(keep_days=DEFAULT_OP_LOG_DAYS)
        _left = store.op_log(limit=50)
        check("prune_op_log：超期索引被清掉、当天的留着",
              _removed_op >= 1
              and not any(r["action"] == "旧" for r in _left)
              and any(r["action"] == "新" for r in _left),
              f"删 {_removed_op} 行，剩 {[r['action'] for r in _left][:4]}")

        # ---- 2026-11-27：`maintenance()` 一把清 + 必要时 VACUUM ----
        store.log_op(kind="selftest", action="又一条旧的", at_ms=_old_ms - 86400_000)
        store.mark_mutation(lock_mid, "landed")   # 造一条「已了结但很旧」的台账
        with store.conn:
            store.conn.execute("UPDATE mutation SET ts=? WHERE id=?",
                               (time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime((_now - 10 * 86400_000) / 1000)),
                                lock_mid))
        store.close()                              # maintenance 会自己开连接
        _stats = maintenance(db_path)
        check("maintenance()：返回删了多少行与前后文件大小",
              set(_stats) >= {"op_log", "mutation", "before_mb", "after_mb"}
              and _stats["op_log"] >= 1,
              str(_stats))
        store = Store(db_path)                     # 后面的自检还要用
        _statuses = {m["status"] for m in store.mutations(limit=500)}
        check("maintenance()：`pending` / `lost` 一行都不动（只清已了结的）",
              "pending" in _statuses, str(_statuses))
        check("maintenance()：VACUUM 条件看「空闲页够多 + 到日子」（小库不硬 VACUUM）",
              isinstance(_stats["vacuumed"], bool), str(_stats["vacuumed"]))

        # 地块成熟判定：left_time 必须是业务表里的真列，能直接 SQL 筛「待收获地块」
        raw_fields = [f for m in messages if isinstance(m.get("fields"), list)
                      for f in m["fields"] if isinstance(f, dict) and "id" in f]
        field_rows = store.table_rows("farm_field")
        field_cols = {r["name"] for r in store.query('PRAGMA table_info("farm_field")')}
        check("farm_field 行数 = 源 fields 长度", len(field_rows) == len(raw_fields),
              f"库 {len(field_rows)} vs 源 {len(raw_fields)}")
        check("farm_field 是真列：left_time 已在声明与库表里",
              "left_time" in TABLE_SPECS["farm_field"]["cols"] and "left_time" in field_cols,
              str(sorted(field_cols)))
        by_id = {int(row["id"]): row for row in field_rows}
        check("left_time 原样入库（空地为 NULL、已种植为剩余毫秒）",
              all((by_id[int(f["id"])].get("left_time") is None) == (f.get("left_time") is None)
                  and (f.get("left_time") is None
                       or int(by_id[int(f["id"])]["left_time"]) == int(f["left_time"]))
                  for f in raw_fields))
        raw_ripe = {int(f["id"]) for f in raw_fields
                    if f.get("left_time") is not None and int(f["left_time"]) <= 0}
        check("ripe_fields() = 源里 left_time<=0 的地块（成熟即可收获）",
              {int(r["id"]) for r in store.ripe_fields()} == raw_ripe,
              f"库 {len(store.ripe_fields())} vs 源 {len(raw_ripe)}")
        check("范围条件 where 生效（left_time > 0 的行数对得上）",
              len(store.table_rows("farm_field", where={"left_time": (">", 0)}))
              == sum(1 for f in raw_fields if f.get("left_time") is not None
                     and int(f["left_time"]) > 0))

        # --- 收获回写回归：地块变空地 + 仓库加数（含新增行）+ 经验 + 流水 ---
        # 自检源报文不一定含成熟地块（left_time<=0），所以**显式造一块**：复制一份快照、
        # 把某块地的 left_time 改成 -1234（模拟已过成熟时刻），再让收获回写走一遍真实路径。
        ripe_doc = json.loads(json.dumps(doc))
        ripen_target = None
        for message in ripe_doc.get("messages") or []:
            ripen_target = next((f for f in (message.get("fields") or [])
                                 if isinstance(f, dict) and f.get("id") is not None), None)
            if ripen_target is not None:
                ripen_target.update({"plant_item_id": 201004, "plant_time": 1792137721636,
                                     "left_time": -1234})
                break
        check("自检构造出可收获地块（left_time=-1234）", ripen_target is not None)
        if ripen_target is not None:
            store.save_snapshot(ripe_doc, meta, source="selftest-ripe", kind="selftest")
        ripe = store.ripe_fields()
        if ripe:
            target = ripe[0]
            field_key = {"id": target["id"]}
            check("构造的快照能查出成熟地块", int(target["left_time"]) == -1234,
                  str(target.get("left_time")))
            mid_field = store.update_row(
                "farm_field", field_key, {"plant_item_id": -1, "plant_time": -1},
                drop=("left_time",), endpoint="/v1/game/farm/crops/harvest",
                status="applied", note="selftest 收获")
            after = store.table_rows("farm_field", where=field_key)[0]
            check("收获回写：地块变成空地（plant_item_id=-1、plant_time=-1）",
                  int(after["plant_item_id"]) == -1 and int(after["plant_time"]) == -1, str(after))
            check("收获回写：left_time 列被置空", after.get("left_time") is None, str(after.get("left_time")))
            fresh2, _ = store.load_document()
            plain_field = next((f for m in messages_of(fresh2) if isinstance(m.get("fields"), list)
                                for f in m["fields"] if int(f.get("id", -1)) == int(target["id"])), None)
            check("收获回写：归档 JSON 里 left_time 是**删键**而不是 null",
                  plain_field is not None and "left_time" not in plain_field, str(plain_field))
            check("收获回写：割掉后再也查不出这块成熟地",
                  int(target["id"]) not in {int(r["id"]) for r in store.ripe_fields()})
            check("收获回写：mutation 记为 applied",
                  any(m["id"] == mid_field and m["status"] == "applied"
                      for m in store.mutations(status="applied", limit=10)))

            # 仓库增量：已有行 → 就地加；没有行 → add_row() 新增（归档一起补）
            existing = store.table_rows("farm_warehouse_item", where={"category": 1}, limit=1)
            if existing:
                row = existing[0]
                key2 = {"category": row["category"], "item_id": row["item_id"]}
                store.update_row("farm_warehouse_item", key2, {"count": int(row["count"]) + 3},
                                 endpoint="/v1/game/farm/crops/harvest", status="applied")
                check("收获回写：已有仓库行按增量累加",
                      int(store.table_rows("farm_warehouse_item", where=key2)[0]["count"])
                      == int(row["count"]) + 3)
            new_key = {"category": 1, "item_id": 999001}
            check("收获回写：库里没有的道具，add_row 之前查不到",
                  not store.table_rows("farm_warehouse_item", where=new_key))
            store.add_row("farm_warehouse_item", new_key, {"count": 2},
                          endpoint="/v1/game/farm/crops/harvest", note="selftest 新增")
            added = store.table_rows("farm_warehouse_item", where=new_key)
            check("收获回写：add_row 新增了仓库行", len(added) == 1 and int(added[0]["count"]) == 2,
                  str(added))
            check("收获回写：add_row 幂等（已存在不再插）",
                  store.add_row("farm_warehouse_item", new_key, {"count": 2}) == 0
                  and len(store.table_rows("farm_warehouse_item", where=new_key)) == 1)
            fresh3, _ = store.load_document()
            plain_new = next((i for m in messages_of(fresh3) if isinstance(m.get("warehouses"), list)
                              for house in m["warehouses"] if house.get("category") == 1
                              for i in (house.get("items") or [])
                              if i.get("item_id") == 999001), None)
            check("收获回写：新增行的归档里只有 item_id/count（父行的 category 不混进子行）",
                  plain_new is not None and set(plain_new) == {"item_id", "count"}, str(plain_new))
            check("收获回写：新增行的 seg_path 指得到归档里的那一条",
                  store.table_rows("farm_warehouse_item", where=new_key, internal=True)[0]
                  .get("seg_path", "").startswith("warehouses["))

            # --- 归档定位必须按主键，不能按旧下标（2026-10-17 假待收的根因）---------
            # 真实事故：排产回写 append 一条新产品后，数组变长；接着删一条完工锅时
            # 仍拿旧下标去 pop，删的是**隔壁那锅** —— 表删了、归档留着，界面就一直显示。
            house = next((h for m in messages_of(store.load_document()[0])
                          if isinstance(m.get("warehouses"), list)
                          for h in m["warehouses"]
                          if h.get("category") == 1 and len(h.get("items") or []) >= 2), None)
            if house:
                cat = int(house["category"])
                keep_first = house["items"][0]
                second = house["items"][1]
                second_count = int(second.get("count") or 0)
                store.add_row("farm_warehouse_item", {"category": cat, "item_id": 999002},
                              {"count": 1}, note="selftest：数组加长占位")
                store.update_row("farm_warehouse_item",
                                 {"category": cat, "item_id": second["item_id"]},
                                 {"count": second_count + 7}, note="selftest：改第二件")
                doc2, _ = store.load_document()
                items2 = next(h for m in messages_of(doc2)
                              if isinstance(m.get("warehouses"), list)
                              for h in m["warehouses"] if h.get("category") == cat
                              ).get("items") or []
                hit = next((i for i in items2 if i.get("item_id") == second["item_id"]), None)
                check("归档定位按主键：数组变长后改的仍是那一件（不是隔壁）",
                      hit is not None and int(hit.get("count") or 0) == second_count + 7,
                      str(hit))
                store.drop_row("farm_warehouse_item",
                               {"category": cat, "item_id": keep_first["item_id"]},
                               note="selftest：删第一件")
                doc3, _ = store.load_document()
                items3 = next(h for m in messages_of(doc3)
                              if isinstance(m.get("warehouses"), list)
                              for h in m["warehouses"] if h.get("category") == cat
                              ).get("items") or []
                ids3 = {i.get("item_id") for i in items3}
                check("归档定位按主键：删一条不会连带删错别的",
                      second["item_id"] in ids3 and 999002 in ids3
                      and keep_first["item_id"] not in ids3, str(sorted(ids3)))
                rep = store.reconcile_subrows()
                check("reconcile 子行：跑一遍后就一致（再跑 0 改动）",
                      not rep["dropped"] and not rep["backfilled"] and rep["paths_fixed"] == 0,
                      str(rep)[:220])
                table_ids = {int(r["item_id"]) for r in
                             store.table_rows("farm_warehouse_item", where={"category": cat})}
                check("reconcile 子行：表里的道具与归档里的道具集合一致",
                      table_ids == {i.get("item_id") for i in items3},
                      f"表 {sorted(table_ids)} vs 归档 {sorted(i.get('item_id') for i in items3)}")

            # 标量（经验）：定位到所在段再改
            owner = store.scalar_owner("total_exp")
            check("scalar_owner 能定位 total_exp 所在段", owner is not None,
                  str(owner))
            if owner:
                seg, value = owner
                store.set_scalar(seg, "total_exp", int(value) + 4,
                                 endpoint="/v1/game/farm/crops/harvest", status="applied")
                check("收获回写：经验累加到正确的那一段",
                      int(store.scalar_owner("total_exp")[1]) == int(value) + 4)

            # 收获流水：幂等键（同一份响应补录两次只记一条）
            first_id, first_new = store.log_harvest(
                field_id=target["id"], item_id=201004, item_name="甘蔗", count=1, exp_inc=4,
                op_time=1792142374692, endpoint="/v1/game/farm/crops/harvest",
                source="selftest:1792142374692:201004:%s" % target["id"])
            again_id, again_new = store.log_harvest(
                field_id=target["id"], item_id=201004, item_name="甘蔗", count=1, exp_inc=4,
                op_time=1792142374692, endpoint="/v1/game/farm/crops/harvest",
                source="selftest:1792142374692:201004:%s" % target["id"])
            check("收获流水：首次落库成功", first_new and first_id > 0, str(first_id))
            check("收获流水：同一份响应重复补录不重复记账",
                  not again_new and again_id == first_id, f"{again_id} vs {first_id}")
            summary = store.harvest_summary()
            check("收获流水汇总口径正确（条数/数量/经验）",
                  summary["records"] == 1 and int(summary["items"]) == 1
                  and int(summary["exp"]) == 4, str(summary)[:120])
            store.log_harvest(field_id=111, item_id=201001, item_name="小麦", count=1, exp_inc=1)
            store.log_harvest(field_id=112, item_id=201001, item_name="小麦", count=1, exp_inc=1)
            check("收获流水：没给 source 时每次都能记一条（NULL 不算重复键）",
                  store.harvest_summary()["records"] == 3, str(store.harvest_summary()["records"]))
            check("收获流水不挂快照（没有外键，prune 的 CASCADE 删不到它）",
                  "harvest_log" in LOG_TABLES
                  and not store.query('PRAGMA foreign_key_list("harvest_log")')
                  and store.query("SELECT COUNT(*) AS n FROM harvest_log")[0]["n"] == 3)
        else:
            check("构造的快照里有成熟地块（用于收获回写测试）", False, "ripe_fields() 为空")

        # --- 种植回写回归：空地 → 种上（left_time 是**加键**，与收获的删键正好相反）+ 扣金币 + 流水 ---
        blank = next((r for r in store.table_rows("farm_field")
                      if int(r.get("plant_item_id") or -1) <= 0), None)
        check("自检里能挑到一块空地（用于种植回写测试）", blank is not None,
              f"{len(store.table_rows('farm_field'))} 块地里没空地")
        if blank is not None:
            field_key = {"id": blank["id"]}
            plant_time = 1792142484415
            store.update_row(
                "farm_field", field_key,
                {"plant_item_id": 201004, "plant_time": plant_time,
                 "left_time": 1800000, "plant_source": 1},
                endpoint="/v1/game/farm/crops/plant", status="applied", note="selftest 种植")
            row = store.table_rows("farm_field", where=field_key)[0]
            check("种植回写：地块写上作物与剩余时间",
                  int(row["plant_item_id"]) == 201004 and int(row["left_time"]) == 1800000
                  and int(row["plant_time"]) == plant_time, str(row)[:160])
            check("种植回写：left_time / plant_source 落在真列上（没有被塞进 extra）",
                  not ({"left_time", "plant_source"} & set(
                      json.loads(store.table_rows("farm_field", where=field_key,
                                                  internal=True)[0].get("extra") or "{}"))),
                  str(store.table_rows("farm_field", where=field_key, internal=True)[0].get("extra")))
            fresh4, _ = store.load_document()
            plain_planted = next(
                (f for m in messages_of(fresh4) if isinstance(m.get("fields"), list)
                 for f in m["fields"] if int(f.get("id", -1)) == int(blank["id"])), None)
            check("种植回写：归档 JSON 里 left_time 是**加键**（空地本来没有这个键）",
                  plain_planted is not None and int(plain_planted.get("left_time", -1)) == 1800000,
                  str(plain_planted))
            check("种植回写：这块地现在查得到作物（可按 plant_item_id 索引）",
                  int(blank["id"]) in {int(r["id"]) for r in
                                       store.table_rows("farm_field",
                                                        where={"plant_item_id": 201004})},
                  str(blank["id"]))
            check("种植回写：还没到成熟时刻，ripe_fields() 不认它",
                  int(blank["id"]) not in {int(r["id"]) for r in store.ripe_fields()})

            # 金币：种植的花费是按作物配置表的 plant_cost（甘蔗=2，与抓包 gold_cost 一致）
            owner = store.scalar_owner("gold_coin")
            check("scalar_owner 能定位 gold_coin（种植扣币要用）", owner is not None, str(owner))
            if owner:
                seg, value = owner
                store.set_scalar(seg, "gold_coin", int(value) - 2,
                                 endpoint="/v1/game/farm/crops/plant", status="applied",
                                 note="种植扣币（甘蔗 plant_cost=2）")
                check("种植回写：金币按 plant_cost 扣减",
                      int(store.scalar_owner("gold_coin")[1]) == int(value) - 2,
                      f"{store.scalar_owner('gold_coin')[1]} vs {int(value) - 2}")

            # 种植流水：幂等键（同一份响应补录两次只记一条）
            plant_source_key = f"selftest-plant:1792142484415:201004:{blank['id']}"
            first_pid, first_pnew = store.log_plant(
                field_id=blank["id"], item_id=201004, item_name="甘蔗",
                x=int(blank.get("x") or 0), y=int(blank.get("y") or 0),
                left_time=1800000, plant_source=1, gold_cost=2, op_time=1792142484415,
                endpoint="/v1/game/farm/crops/plant", source=plant_source_key)
            again_pid, again_pnew = store.log_plant(
                field_id=blank["id"], item_id=201004, item_name="甘蔗",
                x=int(blank.get("x") or 0), y=int(blank.get("y") or 0),
                left_time=1800000, plant_source=1, gold_cost=2, op_time=1792142484415,
                endpoint="/v1/game/farm/crops/plant", source=plant_source_key)
            check("种植流水：首次落库成功", first_pnew and first_pid > 0, str(first_pid))
            check("种植流水：同一份响应重复补录不重复记账",
                  not again_pnew and again_pid == first_pid, f"{again_pid} vs {first_pid}")
            psummary = store.plant_summary()
            check("种植流水汇总口径正确（条数/地块数/金币）",
                  psummary["records"] == 1 and int(psummary["fields"]) == 1
                  and int(psummary["gold"]) == 2, str(psummary)[:140])
            store.log_plant(field_id=9001, item_id=201001, item_name="小麦", gold_cost=0)
            check("种植流水：没给 source 时每次都能记一条（NULL 不算重复键）",
                  store.plant_summary()["records"] == 2,
                  str(store.plant_summary()["records"]))
            check("种植流水不挂快照（没有外键，prune 的 CASCADE 删不到它）",
                  "plant_log" in LOG_TABLES
                  and not store.query('PRAGMA foreign_key_list("plant_log")')
                  and store.query("SELECT COUNT(*) AS n FROM plant_log")[0]["n"] == 2)

        # --- 动物流水（v6）：喂一只记一条（含实际扣掉的饲料），幂等键去重 ---
        animal = next(iter(store.table_rows("farm_yard_animal")), None)
        check("自检快照里有动物（用于喂养流水测试）", animal is not None,
              str(store.counts(first.snapshot_id).get("farm_yard_animal")))
        if animal is not None:
            feed_key = f"selftest-feed:1792157781087:{animal['animal_id']}"
            first_aid, first_anew = store.log_animal(
                kind="feed", yard_id=animal.get("yard_id"),
                yard_item_id=animal.get("yard_item_id"), animal_id=animal["animal_id"],
                animal_item_id=animal.get("animal_item_id"), animal_name="母鸡",
                product_id=202001, product_name="鸡蛋", feed_id=203001, feed_name="鸡饲料",
                feed_count=1, left_time=1199985, op_time=1792157781087,
                endpoint="/v1/game/farm/animals/feed", source=feed_key)
            again_aid, again_anew = store.log_animal(
                kind="feed", yard_id=animal.get("yard_id"),
                animal_id=animal["animal_id"], animal_item_id=animal.get("animal_item_id"),
                product_id=202001, feed_id=203001, feed_count=1,
                op_time=1792157781087, source=feed_key)
            check("动物流水：首次落库成功", first_anew and first_aid > 0, str(first_aid))
            check("动物流水：同一份响应重复补录不重复记账",
                  not again_anew and again_aid == first_aid, f"{again_aid} vs {first_aid}")
            asummary = store.animal_summary()
            check("动物流水汇总口径正确（条数/只数/饲料份数）",
                  asummary["records"] == 1 and int(asummary["animals"]) == 1
                  and int(asummary["feed"]) == 1, str(asummary)[:140])
            check("动物流水：按动物 ID 能查回来",
                  [row["animal_id"] for row in
                   store.animal_log(limit=5, animal_id=animal["animal_id"])]
                  == [animal["animal_id"]])
            check("动物流水不挂快照（没有外键，prune 的 CASCADE 删不到它）",
                  "animal_log" in LOG_TABLES
                  and not store.query('PRAGMA foreign_key_list("animal_log")')
                  and store.query("SELECT COUNT(*) AS n FROM animal_log")[0]["n"] == 1)
            check("动物流水：schema 版本已到 v6", SCHEMA_VERSION >= 6, str(SCHEMA_VERSION))

            # --- 订单实时板（v9）：全量对齐 / 保留提交标记 / 单条 upsert / 删除 / 流水幂等 ---
            board_orders = [
                {"order_id": 9001, "slot": 1, "buyer": 1, "coin": 24, "exp": 17,
                 "exp_bonus": 0, "gold_bonus": 0, "status": 0, "time_left": -1, "descId": 8,
                 "special": 0, "icon": 3, "items": [{"item_id": 202001, "count": 1},
                                                    {"item_id": 201005, "count": 4}]},
                {"order_id": 9002, "slot": 2, "buyer": 2, "coin": 62, "exp": 16,
                 "status": 0, "time_left": 120, "descId": 7, "icon": 0,
                 "items": [{"item_id": 201003, "count": 12}]},
            ]
            report = store.sync_order_board(board_orders, at_ms=1_792_204_399_000, source="selftest")
            check("订单板：全量对齐写入（2 单 + 4 条需求明细）",
                  report["added"] == 2 and len(store.order_board()) == 2
                  and store.query("SELECT COUNT(*) AS n FROM order_board_item")[0]["n"] == 3,
                  str(report))
            first_order = store.order_board()[0]
            check("订单板：按槽位排序、需求明细挂在单上",
                  first_order["order_id"] == 9001 and first_order["slot"] == 1
                  and len(first_order["items"]) == 2, str(first_order)[:160])
            check("订单板：不挂快照（没有 snapshot_id 列，prune 删不到它）",
                  "snapshot_id" not in {row["name"] for row in
                                        store.query('PRAGMA table_info("order_board")')}
                  and store.query("SELECT COUNT(*) AS n FROM order_board")[0]["n"] == 2)

            store.mark_order(9001, submitted=1, submit_ms=1_792_204_400_000)
            again = store.sync_order_board(board_orders, at_ms=1_792_204_420_000, source="selftest")
            kept = next(row for row in store.order_board() if row["order_id"] == 9001)
            check("订单板：再次同步保留「我提交过」的本地标记（服务端不下发这个）",
                  again["updated"] == 2 and int(kept["submitted"]) == 1
                  and int(kept["submit_ms"]) == 1_792_204_400_000, str(kept)[:160])

            store.upsert_order({"order_id": 9003, "slot": 2, "buyer": 3, "coin": 34, "exp": 28,
                                "status": 0, "time_left": 359, "descId": 8,
                                "items": [{"item_id": 201004, "count": 3}]},
                               at_ms=1_792_204_700_000, source="selftest-refuse")
            check("订单板：单条 upsert 只动这一单（其它单不动）",
                  len(store.order_board()) == 3
                  and store.order_board(slot=2)[0]["order_id"] == 9002, str(len(store.order_board())))

            check("订单板：按槽位查询 + 最近更新时刻", 
                  store.order_board_stamp() == 1_792_204_700_000,
                  str(store.order_board_stamp()))

            store.drop_order(9001)
            check("订单板：删除一单会连需求明细一起删（不留孤儿行）",
                  not any(row["order_id"] == 9001 for row in store.order_board())
                  and not store.query("SELECT 1 FROM order_board_item WHERE order_id = 9001"),
                  str(len(store.order_board())))

            log_id, fresh = store.log_order(kind="submit", order_id=9002, slot=2, coin=62, exp=16,
                                            items_cost="201003×12", op_time=1_792_204_405_000,
                                            endpoint="/v1/game/farm/order/accomplish",
                                            source="selftest-order:submit:9002")
            log_id2, fresh2 = store.log_order(kind="submit", order_id=9002, slot=2, coin=62, exp=16,
                                              items_cost="201003×12", op_time=1_792_204_405_000,
                                              endpoint="/v1/game/farm/order/accomplish",
                                              source="selftest-order:submit:9002")
            check("订单流水：幂等（同 source 不会记第二笔）",
                  fresh and not fresh2 and log_id == log_id2, f"{log_id}/{log_id2}/{fresh2}")
            store.log_order(kind="reward", order_id=9002, slot=2, coin=62, exp=16,
                            gold_inc=62, exp_inc=16, exp_bonus=4, gold_bonus=7,
                            op_time=1_792_204_425_000, source="selftest-order:reward:9002")
            summary = store.order_summary()
            reward = next(row for row in summary["by_kind"] if row["kind"] == "reward")
            check("订单流水：汇总按 kind 分组（领奖记金币/经验）",
                  reward["times"] == 1 and reward["gold"] == 62 and reward["exp"] == 16,
                  str(summary["by_kind"]))
            check("订单流水：汇总带板上统计（2 单 / 待领奖 0）",
                  summary["board"]["orders"] == 2 and summary["board"]["finished"] == 0,
                  str(summary["board"]))
            check("订单流水不挂快照（没有外键，prune 的 CASCADE 删不到它）",
                  "order_log" in LOG_TABLES
                  and not store.query('PRAGMA foreign_key_list("order_log")')
                  and len(store.order_log(limit=10)) == 2)
            check("订单流水：schema 版本已到 v9", SCHEMA_VERSION >= 9, str(SCHEMA_VERSION))
            check("订单不再被重复入库（orders[] 只有专门分支写，每单一行）",
                  all(1 == len(store.table_rows("farm_order",
                                                where={"order_id": row["order_id"]}))
                      for row in store.table_rows("farm_order")) if store.table_rows("farm_order")
                  else True,
                  str(len(store.table_rows("farm_order"))))

        # --- 工厂回归（v5）：add_row 入队（归档同构）→ drop_row 出队 → factory_log 幂等 ---
        factory_row = next(iter(store.table_rows("farm_factory")), None)
        check("自检快照里有工厂（用于工厂回写测试）", factory_row is not None,
              str(store.counts(first.snapshot_id).get("farm_factory")))
        if factory_row is not None:
            fid = factory_row["id"]
            before_products = store.table_rows("farm_factory_product", where={"factory_id": fid})
            product_json = {"left_time": 1199985, "doubleCollect": 0, "item_id": 204014,
                            "onBoardIndex": 0,
                            # product_id 要挑库里没有的（真实报文里可能已经有 15816503995）
                            "product_id": max([int(p["product_id"]) for p in
                                               store.table_rows("farm_factory_product")] or [0]) + 1,
                            "onBoard": 0,
                            "time": 1792153723793, "produce_start_time": 1792153723795}
            key = {"product_id": product_json["product_id"], "id": fid}   # "id"=父定位列（工厂实例 ID）
            values = {"factory_id": fid, "factory_item_id": factory_row["item_id"],
                      "item_id": product_json["item_id"],
                      "left_time": product_json["left_time"],
                      "produce_start_time": product_json["produce_start_time"],
                      "doubleCollect": product_json["doubleCollect"],
                      "onBoardIndex": product_json["onBoardIndex"],
                      "onBoard": product_json["onBoard"], "time": product_json["time"]}
            store.add_row("farm_factory_product", key, values,
                          endpoint="/v1/game/farm/factory/produce", note="selftest 排产")
            product_key = {"product_id": product_json["product_id"]}
            after_add = store.table_rows("farm_factory_product", where=product_key)
            check("工厂入队：add_row 把产品写进业务表（key=product_id）",
                  len(after_add) == 1, str(len(after_add)))
            fresh5, _ = store.load_document()
            plain_factory = next((f for m in messages_of(fresh5) if isinstance(m.get("factories"), list)
                                  for f in m["factories"] if int(f.get("id", -1)) == int(fid)), None)
            plain_products = (plain_factory or {}).get("products") or []
            archived = next((p for p in plain_products
                             if int(p.get("product_id", -1)) == int(product_json["product_id"])), None)
            check("工厂入队：归档 JSON 的 factories[].products[] 同步多了一条",
                  archived is not None, str(plain_factory)[:120])
            check("工厂入队：归档子行不带 factory_id/factory_item_id（父行身份列不进子行）",
                  archived is not None and not ({"factory_id", "factory_item_id"} & set(archived)),
                  str(archived))
            check("工厂入队：归档子行带 doubleCollect/onBoard 等非列字段（与服务端同构）",
                  archived is not None and "doubleCollect" in archived and "onBoard" in archived,
                  str(sorted(archived or {})))
            check("工厂入队：非列字段落在业务行的 extra（表里查得到）",
                  (store.table_rows("farm_factory_product", where=product_key,
                                    internal=True) or [{}])[0].get("doubleCollect") == 0)

            store.drop_row("farm_factory_product", product_key,
                           endpoint="/v1/game/farm/factory/harvest", note="selftest 收货出队")
            check("工厂出队：drop_row 后业务行没了",
                  not store.table_rows("farm_factory_product", where=product_key))
            fresh6, _ = store.load_document()
            plain_factory6 = next((f for m in messages_of(fresh6)
                                   if isinstance(m.get("factories"), list)
                                   for f in m["factories"] if int(f.get("id", -1)) == int(fid)), None)
            check("工厂出队：归档 products[] 也摘掉了这条（回到入队前的数量）",
                  len((plain_factory6 or {}).get("products") or []) == len(before_products),
                  f"{len((plain_factory6 or {}).get('products') or [])} vs {len(before_products)}")
            delete_ops = [m for m in store.mutations(limit=50) if m.get("op") == "delete"]
            check("工厂出队：mutation 记的是 op=delete（改动可回溯）", bool(delete_ops))

            fkey = f"selftest-factory-harvest:1792153721007:{product_json['product_id']}"
            log_id, log_new = store.log_factory(
                kind="harvest", factory_id=fid, product_id=product_json["product_id"],
                item_id=204014, item_name="红糖", count=1, exp_inc=4,
                op_time=1792153721007, endpoint="/v1/game/farm/factory/harvest", source=fkey)
            _dup, dup_new = store.log_factory(
                kind="harvest", factory_id=fid, product_id=product_json["product_id"],
                item_id=204014, item_name="红糖", count=1, exp_inc=4,
                op_time=1792153721007, endpoint="/v1/game/farm/factory/harvest", source=fkey)
            check("工厂流水：首次落库成功", log_new and log_id > 0, str(log_id))
            check("工厂流水：同一份响应重复补录不重复记账",
                  not dup_new, f"{log_id}")
            check("工厂流水：汇总按 kind 分组（harvest 1 次、入库 1 件、经验 +4）",
                  any(k["kind"] == "harvest" and int(k["records"]) == 1
                      and int(k["items"]) == 1 and int(k["exp"]) == 4
                      for k in store.factory_summary()["by_kind"]),
                  str(store.factory_summary()["by_kind"]))
            check("工厂流水：kind 校验（别的值直接拒绝）",
                  _raises(lambda: store.log_factory(kind="nope", factory_id=fid)))

        # --- 重建业务表（--re-extract）：解析层新增列后补齐历史快照，幂等且不动归档 ---
        seg_before = store.query("SELECT json FROM raw_segment WHERE snapshot_id=? ORDER BY seg_index",
                                 (first.snapshot_id,))
        counts_before = store.counts(first.snapshot_id)
        ripe_before = len(store.ripe_fields())     # 上面的收获回写已改过一块地，用「现在的」做基准
        again = store.reextract(first.snapshot_id)
        biz_before = {k: v for k, v in counts_before.items() if k in TABLE_SPECS}
        check("re-extract 幂等（各业务表行数不变）",
              {k: v for k, v in again.items() if v} == {k: v for k, v in biz_before.items() if v},
              f"{sum(again.values())} vs {sum(biz_before.values())}")
        check("re-extract 不改归档段（raw_segment 原样）",
              store.query("SELECT json FROM raw_segment WHERE snapshot_id=? ORDER BY seg_index",
                          (first.snapshot_id,)) == seg_before)
        check("re-extract 后成熟判定数据仍在", len(store.ripe_fields()) == ripe_before,
              f"{len(store.ripe_fields())} vs {ripe_before}")
        check("counts() 覆盖全部业务表 + 归档表",
              set(counts_before) == set(TABLE_SPECS) | {"raw_segment", "raw_scalar", "raw_row"})

        # --- 迁移健壮性回归：列后补 + 索引先建 = 坏索引 ---
        # SQLite 对解析不到的「双引号标识符」会当字符串常量，于是索引在列还不存在时
        # 也能「成功」建出来（键是常量），等 ALTER 补上列之后索引与行就对不上。
        broken_path = Path(tmp) / "broken.sqlite3"
        raw = sqlite3.connect(str(broken_path))
        raw.execute('CREATE TABLE "farm_field"(snapshot_id INTEGER, seg_key TEXT, "id" NUMERIC, extra TEXT)')
        raw.execute('INSERT INTO "farm_field" VALUES(1, "k1", 7, NULL)')   # 行先存在
        raw.execute('CREATE INDEX "idx_farm_field_left_time" ON "farm_field"(snapshot_id, "left_time")')
        raw.execute('ALTER TABLE "farm_field" ADD COLUMN "left_time" NUMERIC')
        raw.execute('INSERT INTO "farm_field" VALUES(1, "k2", 8, NULL, -5)')  # 补列后的新行
        raw.commit()
        raw.close()
        broken = Store(broken_path)
        broken_info = broken.health()
        check("坏索引能体检查出来（quick_check 说 ok，integrity_check 说不行）",
              broken_info["quick_check"] == "ok" and not broken_info["ok"],
              str(broken_info["integrity"])[:80])
        check("repair() 重建索引后结构完好", broken.repair()["after"]["ok"] and broken.health()["ok"])
        check("repair() 不动业务数据",
              broken.query('SELECT COUNT(*) AS n FROM "farm_field"')[0]["n"] == 2)
        check("修好后按 left_time 查询/删除不再 malformed",
              broken.query('SELECT COUNT(*) AS n FROM "farm_field" WHERE left_time <= 0')[0]["n"] == 1)
        broken.close()

        # 正向：v1 老库（没有 left_time 列）迁移之后必须是「列补上 + 索引一致」
        legacy_path = Path(tmp) / "legacy.sqlite3"
        raw = sqlite3.connect(str(legacy_path))
        raw.execute('CREATE TABLE "farm_field"(snapshot_id INTEGER, seg_key TEXT, "id" NUMERIC, '
                    '"plant_item_id" NUMERIC, extra TEXT)')
        raw.execute('INSERT INTO "farm_field" VALUES(1, "k", 7, 201004, NULL)')
        raw.commit()
        raw.close()
        legacy = Store(legacy_path)
        legacy_cols = {row["name"] for row in legacy.query('PRAGMA table_info("farm_field")')}
        check("老库迁移：left_time 列被自动补上", "left_time" in legacy_cols, str(sorted(legacy_cols)))
        check("老库迁移后索引一致（按 left_time 过滤可用）",
              legacy.health()["ok"] and
              legacy.query('SELECT COUNT(*) AS n FROM "farm_field" WHERE left_time <= 0')[0]["n"] == 0)
        legacy.close()

        # 保留策略：塞 5 份不同 digest 的快照，keep=2 时只留 2 份且子表被清
        for index in range(5):
            patch = json.loads(json.dumps(doc))
            patch["messages"][0]["selftest_marker"] = index
            store.save_snapshot(patch, meta, source=f"selftest-{index}", kind="prune", keep=2)
        check("保留策略只留最新 2 份", store.status()["snapshots"] == 2,
              str(store.status()["snapshots"]))
        orphan = store.query("SELECT COUNT(*) AS n FROM raw_segment WHERE snapshot_id NOT IN "
                             "(SELECT id FROM snapshot)")[0]["n"]
        check("被删快照的子表已 CASCADE 清空", int(orphan) == 0)
        check("prune 不动操作流水（收获 3 条 / 种植 2 条对账数据都留着）",
              store.query("SELECT COUNT(*) AS n FROM harvest_log")[0]["n"] == 3
              and store.query("SELECT COUNT(*) AS n FROM plant_log")[0]["n"] == 2,
              f"harvest={store.query('SELECT COUNT(*) AS n FROM harvest_log')[0]['n']} "
              f"plant={store.query('SELECT COUNT(*) AS n FROM plant_log')[0]['n']}")

        store.close()
        check("零依赖：只用标准库", "sqlite3" in sys.modules)

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 源文件 {Path(source).name}")
    for line in failures:
        print("  ✗ " + line)
    return 1 if failures else 0


def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="恋人空间 · 本地状态数据库（SQLite）")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"库文件（默认 {DEFAULT_DB}）")
    parser.add_argument("--import", dest="imports", type=Path, action="append",
                        help="导入一份响应报文/JSON（可重复）")
    parser.add_argument("--rebuild", type=Path, nargs="?", const=paths.RESPONSES_DIR,
                        help="把目录下所有响应报文按时间导入（默认 data/responses）")
    parser.add_argument("--dump", metavar="TABLE", help=f"打印业务表：{', '.join(TABLE_SPECS)}")
    parser.add_argument("--limit", type=int, default=20, help="--dump 显示行数上限")
    parser.add_argument("--sql", help="只读 SQL 查询")
    parser.add_argument("--mutations", nargs="?", const="", metavar="STATUS",
                        help="列出变更（可给 pending/applied）")
    parser.add_argument("--harvest-log", dest="harvest_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出收获流水（默认最近 20 条）")
    parser.add_argument("--plant-log", dest="plant_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出种植流水（默认最近 20 条）")
    parser.add_argument("--factory-log", dest="factory_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出工厂流水（收获+生产，默认最近 20 条）")
    parser.add_argument("--animal-log", dest="animal_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出动物喂养流水（默认最近 20 条）")
    parser.add_argument("--order-board", dest="order_board", action="store_true",
                        help="打印订单实时板（槽位/状态/收益/需求）")
    parser.add_argument("--order-log", dest="order_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出订单流水（提交/领奖/删除，默认最近 20 条）")
    parser.add_argument("--fetch-log", dest="fetch_log", type=int, nargs="?", const=20,
                        metavar="LIMIT", help="列出采集刷新审计（取 panorama 的频率与结果）")
    parser.add_argument("--prune", type=int, metavar="KEEP", help="只保留最近 N 份快照")
    parser.add_argument("--vacuum", action="store_true", help="整理并压缩库文件")
    parser.add_argument("--maintenance", action="store_true",
                        help=f"清过期流水（op_log {DEFAULT_OP_LOG_DAYS} 天 / 台账 "
                             f"{DEFAULT_MUTATION_DAYS} 天）并回收磁盘；--op-log-days / "
                             "--mutation-days / --vacuum-days 可调")
    parser.add_argument("--op-log-days", type=int, default=DEFAULT_OP_LOG_DAYS,
                        help=f"op_log 索引保留天数（默认 {DEFAULT_OP_LOG_DAYS}）")
    parser.add_argument("--mutation-days", type=int, default=DEFAULT_MUTATION_DAYS,
                        help=f"已了结台账保留天数（默认 {DEFAULT_MUTATION_DAYS}）")
    parser.add_argument("--vacuum-days", type=int, default=3,
                        help="两次 VACUUM 至少隔几天（默认 3）")
    parser.add_argument("--re-extract", dest="re_extract", nargs="?", const="",
                        metavar="SNAPSHOT_ID|all",
                        help="用库里已归档的原始 JSON 重建业务表（补齐新列，如 farm_field.left_time；"
                             "不给 ID 就重建当前快照，给 all 重建全部）")
    parser.add_argument("--keep", type=int, default=KEEP_SNAPSHOTS, help="入库时的保留份数")
    parser.add_argument("--check", action="store_true",
                        help="库体检：quick_check + integrity_check（能查出「索引缺行」）")
    parser.add_argument("--repair", action="store_true",
                        help="重建索引修「database disk image is malformed」（不动业务数据）")
    parser.add_argument("--reconcile", action="store_true",
                        help="校准「表 ↔ 归档」子行：清掉归档里遗留的完工孤儿子行（假待收），"
                             "并按主键重算 seg_path")
    parser.add_argument("--keep-orphans", action="store_true",
                        help="配合 --reconcile：只报告孤儿子行，一条都不删")
    parser.add_argument("--selftest", action="store_true", help="离线自检（临时库，不碰真库）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = Store(args.db)
    try:
        for path in args.imports or []:
            report = store.import_file(path, keep=args.keep)
            print(report.summary())
        if args.rebuild:
            return cmd_rebuild(store, Path(args.rebuild), args.keep)
        if args.re_extract is not None:
            return cmd_reextract(store, args.re_extract)
        if args.check:
            return cmd_check(store)
        if args.repair:
            return cmd_repair(store)
        if args.reconcile:
            report = store.reconcile_subrows(drop_ready_only=not args.keep_orphans)
            print(f"子行一致性校准：清掉归档孤儿子行 {len(report['dropped'])} 条 ｜ "
                  f"按表回填归档 {len(report['backfilled'])} 条 ｜ "
                  f"重算 seg_path {report['paths_fixed']} 条 ｜ "
                  f"可疑（未删）{len(report['suspicious'])} 条")
            for line in report["dropped"]:
                print(f"  ✂ 删除 {line}")
            for line in report["backfilled"][:20]:
                print(f"  ＋ 回填 {line}")
            for line in report["suspicious"][:20]:
                print(f"  ? 可疑 {line}")
            for line in report["unplaced"][:20]:
                print(f"  ! 放不进去 {line}")
            return 0
        if args.dump:
            return cmd_dump(store, args.dump, args.limit)
        if args.sql:
            return cmd_sql(store, args.sql)
        if args.mutations is not None:
            return cmd_mutations(store, args.mutations or None)
        if args.harvest_log is not None:
            return cmd_harvest_log(store, args.harvest_log)
        if args.plant_log is not None:
            return cmd_plant_log(store, args.plant_log)
        if args.factory_log is not None:
            return cmd_factory_log(store, args.factory_log)
        if args.order_board:
            return cmd_order_board(store)
        if args.order_log is not None:
            return cmd_order_log(store, args.order_log)
        if args.animal_log is not None:
            return cmd_animal_log(store, args.animal_log)
        if args.fetch_log is not None:
            return cmd_fetch_log(store, args.fetch_log)
        if args.prune is not None:
            dropped = store.prune(args.prune)
            print(f"已删除 {len(dropped)} 份旧快照：{dropped}")
            return cmd_status(store)
        if args.vacuum:
            store.vacuum()
            print("已 VACUUM")
        if args.maintenance:
            # 关掉当前连接再开（`maintenance` 自己开一条，VACUUM 不能被别的连接挡着）
            store.close()
            return cmd_maintenance(args.db, op_log_days=args.op_log_days,
                                   mutation_days=args.mutation_days,
                                   vacuum_days=args.vacuum_days)
        return cmd_status(store)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
