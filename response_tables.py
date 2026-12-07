#!/usr/bin/env python3
"""把一份响应文件**逐段解析成表格**，并对照 `itemid/` 配置表补上名称等字段。

输入：Reqable 导出的原始 HTTP 报文（状态行 + 头 + 空行 + body）或纯 JSON。
输出：Markdown 表格（默认）+ 可选 CSV（每张表一个文件）。

它做的事
--------
1. 逐 `messages[]` 段输出；段头标注 `msg_type` 的业务名（来自 `catalog.MSG_TYPE_SEMANTIC`）；
2. 段内每个「记录数组」→ 一张表：列 = 出现过的键（**表头自动加中文注释**）；
3. **有 item_id/itemId 的表自动追加「名称」列**（查配置表）；
4. 记录里的嵌套数组（`products`/`items`/`animals`…）在单元格内渲染成 `白糖×1、棉布×2`；
5. 另外把几条有用的**关系拍平成独立表**：仓库物品清单、订单需求清单、工厂产品清单。

用法
----
    python response_tables.py --file "http/获取所有状态信息/未命名文件夹/[20154] response_..._message.txt"
    python response_tables.py --file X.txt --out data/responses/X-tables.md --csv-dir data/responses/X-csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import catalog as catalog_mod  # noqa: E402

# 表头中文注释（配置表 runtime_field_glossary 之外、这张表里常见的列）
COLUMN_CN = {
    "item_id": "道具ID", "itemId": "道具ID", "id": "对象实例ID", "count": "数量",
    "x": "坐标X", "y": "坐标Y", "rotate": "朝向", "theme": "主题", "time": "写入时间(ms)",
    "skin_item_id": "皮肤ID", "build_status": "建造状态", "plant_item_id": "当前作物ID",
    "plant_time": "种植时间", "product_status": "生产状态", "left_time": "剩余(ms,-1=可收)",
    "produce_start_time": "开始生产时间", "plant_source": "种植来源",
    "next_building_item_id": "升级目标ID", "sweetness": "甜蜜值", "break_level": "破损等级",
    "level": "等级", "capacity": "容量", "products": "产品列表", "slot": "槽位",
    "order_id": "订单ID", "coin": "金币", "exp": "经验", "exp_inc": "获得经验",
    "items": "需求条目", "items_inc": "入库条目", "category": "仓库分类",
    "status": "状态", "buyer": "买家", "descId": "订单描述ID", "icon": "图标",
    "time_left": "剩余时间", "exp_bonus": "经验加成", "gold_bonus": "金币加成",
    "crystal_item_id": "水晶道具ID", "voucher_item_id": "券道具ID", "special": "特殊标记",
    "user_id": "用户ID", "lover_name": "伴侣昵称", "animals": "动物列表",
    "collect_count": "已采集", "bee_count": "蜜蜂数", "task_id": "任务ID",
    "produceTimes": "生产次数", "doubleProduceTimes": "双倍次数",
    "hasNumber": "已拥有", "makeCount": "制作次数", "power": "体力", "unlockLevel": "解锁等级",
    "appear_left_time": "出现剩余(ms)", "reward_state": "奖励状态", "goods_id": "礼包商品ID",
    "left_buy_times": "可购次数", "activity_id": "活动ID", "activityId": "活动ID",
    "date": "日期", "lasting_days": "连续天数", "complete": "完成", "invalid": "失效",
    "second_item_id": "副产物ID", "second_item_count": "副产物数量", "box_status": "箱子状态",
    "product_id": "产品实例ID", "factory_id": "工厂实例ID", "farm_id": "农场ID",
}


def load_doc(path: Path) -> object:
    """读原始 HTTP 报文或纯 JSON。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for marker in ("{", "["):
        index = text.find(marker)
        if index >= 0:
            try:
                return json.loads(text[index:])
            except json.JSONDecodeError:
                continue
    raise SystemExit(f"✗ 无法解析 {path.name}")


def cell(value: object, cat: catalog_mod.Catalog) -> str:
    """单元格渲染：嵌套数组 → 名字×数量；字典 → 紧凑 JSON；其余原样。"""
    if isinstance(value, list):
        if not value:
            return ""
        if all(isinstance(v, dict) for v in value):
            has_item = any(("item_id" in v or "itemId" in v or any(str(k).isdigit() for k in v))
                           for v in value)
            if has_item and len(value) <= 24:
                return catalog_mod.format_items(value)
            if len(value) <= 3:
                return " ".join(json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in value)
            return f"（{len(value)} 条）"
        return "、".join(str(v) for v in value[:8]) + ("…" if len(value) > 8 else "")
    if isinstance(value, dict):
        if not value:
            return ""
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))[:120]
    if isinstance(value, bool):
        return "是" if value else "否"
    return "" if value is None else str(value)


def header_label(key: str) -> str:
    note = COLUMN_CN.get(key) or catalog_mod.get_catalog().glossary.get(key)
    return f"{key}<br>{note}" if note else key


def esc(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def table_for_records(records: list[dict], cat: catalog_mod.Catalog, max_rows: int) -> list[str]:
    """一组同构记录 → Markdown 表；每个「道具类列」后自动插对应的名称列。"""
    keys: list[str] = []
    for record in records:
        for key in record:
            if key not in keys:
                keys.append(key)
    # 常用列前置，便于阅读（先记下原始顺序，避免排序过程中 index 失效）
    priority = ["id", "item_id", "itemId", "name", "category", "slot", "order_id", "factory_id",
                "x", "y", "rotate", "level", "count", "status", "coin", "exp", "user_id",
                "left_time", "produce_start_time", "time", "op_time"]
    order = {key: index for index, key in enumerate(keys)}
    keys.sort(key=lambda k: (priority.index(k) if k in priority else len(priority), order[k]))

    # 每个「道具类列」→ 紧随其后的名称列（列名 → 中文表头）
    name_after = {"item_id": "名称", "itemId": "名称", "plant_item_id": "作物",
                  "next_building_item_id": "升级目标", "animal_item_id": "动物",
                  "cost_item_id": "消耗道具", "train_item_id": "车厢", "second_item_id": "副产物"}
    columns: list[str] = []
    for key in keys:
        columns.append(key)
        if key in name_after:
            columns.append(name_after[key])

    lines = ["| " + " | ".join(header_label(c) for c in columns) + " |",
             "|" + "---|" * len(columns)]
    for record in records[:max_rows]:
        row: list[str] = []
        for column in columns:
            if column in name_after.values():
                source = next(k for k, v in name_after.items() if v == column)
                row.append(cat.name(record.get(source)) or "")
            else:
                row.append(esc(cell(record.get(column), cat)))
        lines.append("| " + " | ".join(row) + " |")
    if len(records) > max_rows:
        lines.append(f"| … | 仅显示前 {max_rows} 行，共 {len(records)} 行 |" +
                     " |" * (len(columns) - 2) if len(columns) > 1 else "")
    return lines


def kv_table(mapping: dict, cat: catalog_mod.Catalog) -> list[str]:
    """标量/字典字段 → 两列键值表。"""
    lines = ["| 字段 | 含义 | 值 |", "|---|---|---|"]
    for key, value in mapping.items():
        note = COLUMN_CN.get(key) or cat.glossary.get(key) or ""
        lines.append(f"| {key} | {note} | {esc(cell(value, cat))} |")
    return lines


def flatten_relations(message: dict, cat: catalog_mod.Catalog, max_rows: int) -> list[tuple[str, list[dict]]]:
    """把几条有用的关系拍平成独立表（每行一条明细）。"""
    out: list[tuple[str, list[dict]]] = []
    # 仓库：所有 category 的物品合并成**一张**表（category 作为列，便于按仓库筛）
    warehouse_rows: list[dict] = []
    for record in message.get("warehouses") or []:
        if isinstance(record, dict) and record.get("items"):
            for item in record["items"]:
                if isinstance(item, dict):
                    warehouse_rows.append({"仓库分类": record.get("category"),
                                           "item_id": item.get("item_id"),
                                           "count": item.get("count")})
    if warehouse_rows:
        out.append(("warehouses[].items → 仓库物品明细", warehouse_rows))
    for key in ("canteenProducts",):
        for record in message.get(key) or []:
            if isinstance(record, dict) and record.get("items"):
                rows = [{"仓库分类": record.get("category"), "item_id": i.get("item_id"),
                         "count": i.get("count")} for i in record["items"] if isinstance(i, dict)]
                if rows:
                    out.append((f"{key}[].items → 物品明细", rows))
    for key in ("orders",):
        rows = []
        for order in message.get(key) or []:
            if not isinstance(order, dict):
                continue
            for item in order.get("items") or []:
                if isinstance(item, dict):
                    rows.append({"order_id": order.get("order_id"), "slot": order.get("slot"),
                                 "coin": order.get("coin"), "status": order.get("status"),
                                 "item_id": item.get("item_id"), "count": item.get("count")})
        if rows:
            out.append((f"{key}[].items → 订单需求明细", rows))
    rows = []
    for factory in message.get("factories") or []:
        if not isinstance(factory, dict):
            continue
        for product in factory.get("products") or []:
            if isinstance(product, dict):
                rows.append({"factory_id": factory.get("id"), "factory_item_id": factory.get("item_id"),
                             "product_id": product.get("product_id"), "item_id": product.get("item_id"),
                             "left_time": product.get("left_time"),
                             "produce_start_time": product.get("produce_start_time")})
    if rows:
        out.append(("factories[].products → 工厂产品明细", rows))
    rows = []
    for yard in message.get("yards") or []:
        if not isinstance(yard, dict):
            continue
        for animal in yard.get("animals") or []:
            if isinstance(animal, dict):
                rows.append({"yard_id": yard.get("id"), "yard_item_id": yard.get("item_id"),
                             "animal_item_id": animal.get("animal_item_id") or animal.get("item_id"),
                             "left_time": animal.get("left_time"),
                             "animal_id": animal.get("animal_id") or animal.get("id")})
    if rows:
        out.append(("yards[].animals → 动物明细", rows))
    rows = []
    for train in message.get("train_list") or []:
        if not isinstance(train, dict):
            continue
        for box in train.get("box_list") or []:
            if isinstance(box, dict):
                rows.append({"train_item_id": train.get("train_item_id"),
                             "slot": box.get("slot"), "item_id": box.get("item_id"),
                             "count": box.get("count"), "second_item_id": box.get("second_item_id"),
                             "second_item_count": box.get("second_item_count"),
                             "coin": box.get("coin"), "exp": box.get("exp"),
                             "box_status": box.get("box_status")})
    if rows:
        out.append(("train_list[].box_list → 火车车厢明细", rows))
    return out


def render(doc: object, title: str, cat: catalog_mod.Catalog, max_rows: int) -> tuple[str, int]:
    messages = doc.get("messages") if isinstance(doc, dict) else None
    lines = [f"# {title}", ""]
    if isinstance(doc, dict) and "result" in doc:
        lines += [f"- `result` = {doc.get('result')}"
                  + (f"，`error_msg` = {doc.get('error_msg')}" if doc.get("error_msg") else ""), ""]
    if not isinstance(messages, list):
        lines += ["（这不是带 `messages` 的响应，按单表渲染）", ""]
        lines += table_for_records([doc] if isinstance(doc, dict) else [], cat, max_rows)
        return "\n".join(lines), 1

    lines += [f"- 消息段：**{len(messages)}** 段", ""]
    lines.append("| 段 | msg_type | 业务名 | 记录数组 | 标量字段 |")
    lines.append("|---|---|---|---|---|")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        lists = [f"{k}[{len(v)}]" for k, v in message.items() if isinstance(v, list)]
        scalars = [k for k, v in message.items() if k != "msg_type" and not isinstance(v, (list, dict))]
        lines.append(f"| {index} | {message.get('msg_type')} | "
                     f"{catalog_mod.MSG_TYPE_SEMANTIC.get(message.get('msg_type'), '?')} | "
                     f"{'、'.join(lists) or '—'} | {len(scalars)} 个 |")
    lines.append("")

    tables = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        msg_type = message.get("msg_type")
        name = catalog_mod.MSG_TYPE_SEMANTIC.get(msg_type, "?")
        lines += ["---", "", f"## 段 {index} · `msg_type={msg_type}` · {name}", ""]

        scalars = {k: v for k, v in message.items() if k != "msg_type" and not isinstance(v, (list, dict))}
        if scalars:
            lines += ["### 标量字段", "", *kv_table(scalars, cat), ""]

        for key, value in message.items():
            if key == "msg_type":
                continue
            if isinstance(value, list) and value and isinstance(value[0], dict):
                lines += [f"### `{key}`（{len(value)} 条）", "",
                          *table_for_records(value, cat, max_rows), ""]
                tables += 1
            elif isinstance(value, list):
                lines += [f"### `{key}`（{len(value)} 条，标量）", "",
                          "、".join(esc(cell(v, cat)) for v in value[:60]) or "（空）", ""]
            elif isinstance(value, dict) and value:
                lines += [f"### `{key}`（对象）", "", *kv_table(value, cat), ""]

        for label, rows in flatten_relations(message, cat, max_rows):
            lines += [f"### {label}（{len(rows)} 行）", "",
                      *table_for_records(rows, cat, max_rows), ""]
            tables += 1
    return "\n".join(lines), tables


def write_csvs(doc: object, csv_dir: Path, cat: catalog_mod.Catalog) -> int:
    csv_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    messages = doc.get("messages") if isinstance(doc, dict) else None
    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            continue
        for key, value in message.items():
            if not (isinstance(value, list) and value and isinstance(value[0], dict)):
                continue
            keys: list[str] = []
            for record in value:
                for k in record:
                    if k not in keys:
                        keys.append(k)
            id_key = next((k for k in ("item_id", "itemId") if k in keys), None)
            target = csv_dir / f"seg{index:02d}_{key}.csv"
            with target.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(keys + (["名称"] if id_key else []))
                for record in value:
                    row = [cell(record.get(k), cat) for k in keys]
                    if id_key:
                        row.append(cat.name(record.get(id_key)) or "")
                    writer.writerow(row)
            written += 1
    return written


def main() -> None:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="把响应文件逐段解析成表格（对照配置表补名称）")
    parser.add_argument("--file", type=Path, required=True, help="原始 HTTP 报文或纯 JSON")
    parser.add_argument("--out", type=Path, help="Markdown 输出路径（默认与输入同目录同名 .md）")
    parser.add_argument("--csv-dir", type=Path, help="同时把每张表导成 CSV 到这里")
    parser.add_argument("--max-rows", type=int, default=300, help="单表最多行数（默认 300）")
    parser.add_argument("--title", help="报告标题")
    args = parser.parse_args()

    if not args.file.is_file():
        raise SystemExit(f"✗ 文件不存在：{args.file}")
    cat = catalog_mod.get_catalog()
    doc = load_doc(args.file)
    title = args.title or f"{args.file.name} —— 逐段解析"
    markdown, tables = render(doc, title, cat, args.max_rows)
    out = args.out or args.file.with_suffix(".tables.md")
    out.write_text(markdown, encoding="utf-8")

    print(f"配置表：道具 {len(cat.products)} / 建筑 {len(cat.buildings)}（快照 {cat.generated_at}）")
    print(f"输入  ：{args.file}")
    print(f"输出  ：{out}（{len(markdown):,} 字符，{tables} 张表）")
    if args.csv_dir:
        count = write_csvs(doc, args.csv_dir, cat)
        print(f"CSV   ：{args.csv_dir}（{count} 个文件）")


if __name__ == "__main__":
    main()
