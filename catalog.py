#!/usr/bin/env python3
"""响应字段解析层 —— 统一把「配置表」挂到所有响应上。

职责
----
1. **道具/建筑 ID → 中文名**（配置表 `data/catalog/farm_catalog_full.json`）；
2. **字段语义**（`runtime_field_glossary` + 本模块补充的常用字段说明）；
3. **集合语义**（`msg_type` → 业务名，如 15=order_board、472=kitchen）；
4. 把上面三层合成为可读报告 `describe_response()`，供各脚本与控制台**自动**调用。

原则
----
* **配置表缺失时优雅降级**（只跳过翻译，不影响请求本身）；
* 只做「读时富化」，**不修改**服务的原始响应语义；
* 不联网、无第三方依赖。
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
CATALOG_DIR = paths.CATALOG_DIR
DEFAULT_CATALOG = CATALOG_DIR / "farm_catalog_full.json"
DEFAULT_CSV = CATALOG_DIR / "farm_building_products.csv"

# 会被当作「道具 ID」翻译的键
# ⚠ 不含 goods_id（那是限时礼包商品 ID，另一个命名空间）
ITEM_KEYS = (
    "item_id", "itemId", "next_building_item_id", "plant_item_id", "cost_item_id",
    "crystal_item_id", "voucher_item_id", "skin_item_id", "train_item_id",
    "containerized_item_id", "reward_item_id", "gift_item_id", "second_item_id",
    "currBuildingObjectItemId",
)
# 属于「实例 ID」的键：只标注类型，不去配置表找名字
INSTANCE_KEYS = (
    "id", "factory_id", "product_id", "product_ids", "farm_id", "order_id",
    "containerized_farm_id", "loveSpaceId", "official_farm_id", "beginner_farm_id",
    "user_id", "male_id", "female_id", "task_id", "activity_id", "box_id",
)
PLACEHOLDER_RE = re.compile(r"^(ITEM_|BUILDING_|PRODUCT_)")

COLLECTION_LABELS = {
    "obstacles": "障碍物", "beehives": "蜂箱", "base_buildings": "基础建筑",
    "pet_houses": "宠物屋", "yards": "兽栏", "sweetbreak_buildings": "甜蜜值建筑",
    "sweetness_buildings": "甜蜜建筑", "fields": "农田", "factories": "工厂",
    "decorations": "装饰", "fruit_trees": "果树", "flower_bushes": "花丛",
    "point_buildings": "点位建筑", "displayItemList": "展示位", "warehouses": "仓库",
    "orders": "订单", "kitchenProducts": "厨房产物", "canteenProducts": "餐厅产物",
    "train_list": "火车", "ships": "轮船", "limitTimesGifts": "限时礼包",
    "tasks": "任务", "activities": "活动", "materialExchangeInfo": "材料兑换",
    "plantLevelModels": "作物等级", "skins": "皮肤", "crops": "作物",
}

# msg_type → 业务名（★ 来自本报告第四章的实测映射；非官方文档）
# 其中 2 / 6 / 102 / 103 已与客户端 bundle（catch/farm-js/main-index.js 的 APIManager
# 消息常量表）逐一对齐：PANORAMA=2、FIELD_HARVEST=6、WAREHOUSE_CHANGE=102、BASIC_INFO=103。
MSG_TYPE_SEMANTIC = {
    1: "factories", 2: "farm_base", 3: "warehouses",
    5: "field_plant", 6: "field_harvest",
    7: "animal_feed", 8: "animal_harvest", 9: "factory_produce", 10: "factory_harvest",
    13: "animal_add", 94: "animal_ripening",
    470: "factory_cancel_produce",
    15: "order_board",
    44: "order_finish",        # ORDER_FINISH：提交完成后该槽位的订单（可能带新单）
    45: "order_reward",        # ORDER_REWARD：领奖成功（无字段，客户端据此把 status=1 的那单摘掉）
    46: "order_quick_next",    # ORDER_QUICK_NEXT：看广告/道具快速刷新订单
    47: "order_next",          # ORDER_NEXT：提交后同槽位的下一单（#22562 实证）
    66: "order_refuse",        # ORDER_REFUSE：删除订单后同槽位的新单（#22625 实证）
    191: "order_next_time",    # ORDER_NEXT_TIME：下一单的时间信息
    226: "order_board_daily",  # MSG_ORDER_BOARD_DAILY_REWARD：orderCount / boxList
    16: "order_pool", 29: "hire_and_panda", 38: "ships", 83: "tasks", 90: "settings",
    102: "warehouse_change", 103: "basic_info", 104: "fishing", 118: "lover_records",
    127: "train", 138: "activities", 154: "misc_154", 172: "ad_limits", 197: "break_package",
    198: "limit_gifts", 215: "is_open", 416: "mail", 421: "activity_list",
    423: "animal_helper", 431: "skins", 451: "plant_levels", 472: "kitchen",
    477: "canteen", 487: "activity_user_a", 488: "activity_user_b", 494: "tuitu",
    600: "member", 620: "reward",
}

# 常用字段的语义补充（配置表自带 runtime_field_glossary，这里是它没覆盖的、我们在抓包里确认过的）
EXTRA_FIELD_NOTES = {
    "msg_type": "响应消息块类型；见 MSG_TYPE_SEMANTIC（如 15=订单板、472=厨房）",
    "items": "条目数组；农场里的元素是 {item_id, count}，item_id 是道具表 ID",
    "items_inc": "本次操作的入库增量：[{item_id, count}]",
    "count": "数量",
    "left_time": "剩余时间（毫秒）：土地上=**距成熟的剩余毫秒**（<=0 即已成熟可收获；空地没有这个键）；"
                 "工厂/兽栏上 -1 表示已完成、可直接收取",
    "produce_start_time": "开始生产时间（毫秒时间戳）",
    "produce_status": "生产状态（0=空闲）",
    "factory_id": "工厂**实例** ID（服务端分配）",
    "exp_inc": "本次获得经验（basic_info 段）；土地收获 = 作物配置表 exp × 收获块数",
    "gold_cost": "本次**扣掉**的金币（basic_info 段）；土地种植 = 作物配置表 plant_cost × 地块数"
                 "（客户端收到就 changeGoldCoin(-gold_cost)）",
    "last_interval": "种植请求里 farmlands 的字段，恒为 1（彩虹币加速路径才用 0）；不是时间量",
    "plant_source": "种植来源：1=普通种植；0=特殊来源（客户端收获时 quantity 从 1 变 2，即产量翻倍）",
    "time_produce": "作物配置表的**生长秒数**（甘蔗 1800 = 30 分）；服务端种下后回的 left_time 就是它×1000",
    "farmlands": "种植请求的 JSON 数组：[{id, last_interval, x, y}]；id=地块实例 ID、x/y=地块坐标",
    "farmland_ids": "收获请求的字段：逗号拼接的地块实例 ID（同一条请求只能一种作物）",
    "product_ids": "工厂收获请求的字段：逗号拼接的产品实例 ID（一条请求只吃一个 factory_id）；"
                   "响应 msg_type=10 段里同名字段 = 本次出队的产品",
    "producecancel": "取消生产 = POST /v1/game/farm/factory/producecancel，参数"
                     " factory_id + product_id + item_id（item_id=被取消产品自身）；"
                     "响应 msg_type=470=FACTORY_CANCEL_PRODUCE **不回显 product_id**"
                     "（product_id=0、products=[]），原料按配置表退还（msg 102 items_inc，"
                     "category=1），进度作废、不发产物不发经验",
    "items_cost": "本次**扣掉**的原料：[{item_id, count}]（工厂生产响应 msg_type=102；红糖=甘蔗×1）",
    "material": "工厂产品配置表的原料清单：[{id, count}]（红糖 204014 = 甘蔗 201004×1）",
    "doubleCollect": "工厂产品的产量翻倍标志（0=普通；收获时 quantity 翻倍）——回写时**原样保留**",
    "onBoard": "工厂产品是否已上架（0/1）——非列字段，落在业务行 extra",
    "onBoardIndex": "工厂产品的上架位序——非列字段，落在业务行 extra",
    "capacity": "工厂队列槽位数（配置表 capacity_min~capacity_max，当前 2）",
    "adAccelerate": "广告加速标志（0=未用）",
    "coin": "金币数",
    "gold_coin": "金币。三种语境别混：①种植**请求参数** `gold_coin=1` 是标志位（恒为 1，不是金额）；"
                 "②**作物配置表**里的 gold_coin = 售价；③**基础段标量** gold_coin = 玩家当前金币数",
    "plant_cost": "作物配置表的**种植花费金币**（甘蔗 2、玉米 1、小麦 0）；实抓 gold_cost 与它吻合",
    "rainbow_coin": "彩虹币",
    "op_time": "服务端操作时间（毫秒）",
    "plant_item_id": "地块当前作物 ID；-1 表示空地",
    "skin_item_id": "皮肤 ID；0 表示默认皮肤",
    "last_days": "打卡天数参数",
    "lasting_days": "连续天数",
    "ids": "本次操作涉及的**地块实例 ID** 列表（msg_type 6 field_harvest 用它回传哪几块地被收了）",
    "adAccelerate": "是否用了广告/角色加速：0=没有；用了角色加速时客户端会回拨 plant_time",
    "farmland_ids": "请求参数：要收获的地块实例 ID，多个用英文逗号连接（游戏端 `fields.map(f=>f.id).join()`）",
    "order_id": "订单实例 ID（order/query 返回；accomplish/reward/refuse 的请求参数就是它）",
    "slot": "订单槽位 1~7（同一槽位会先后放不同的单：交完 → 服务端塞下一单，删掉 → 换一张新单）",
    "descId": "订单描述编号（服务端字段 1~9；客户端用它取文案，本地只做展示）",
    "special": "订单特殊标记（0 = 普通；非 0 的语义未取证）",
    "status": "订单状态：0 = 进行中（未提交）/ 1 = 已完成（等领奖）。「能不能交」是客户端按库存+倒计时算的",
    "time_left": "订单倒计时（**秒**）。>0 时不能提交；-1 = 无倒计时（#22625 删单换来的新单带 359 秒）",
    "appear_left_time": "订单池（msg 16）里「多久后出现在板上」的剩余毫秒",
    "by_rainbow_coin": "请求参数：1 = 缺货时用彩虹币补齐（客户端会弹窗确认）。我们恒发 0，缺货本地就拦",
    "orderCount": "订单板统计（msg 226）：已完成待领奖的单数（#22562 提交后变成 1）",
    "boxList": "订单板每日奖励宝箱状态（msg 226）：boxIndex / getStatus / itemCount",
    "exp_inc": "本次操作增加的经验；领奖时 = 订单的 exp（#22607 实证 17）",
    "gold_inc": "本次操作增加的金币；领奖时 = 订单的 coin（#22607 实证 24）。客户端 onChange 只加这个",
    "exp_bonus": "额外经验（每日订单板加成，客户端只用于**界面展示** exp+exp_bonus，不并入 exp_inc）",
    "gold_bonus": "额外金币（同上，仅展示）",
    "yards_info": "动物请求的 JSON 数组：喂养 = [{yard_id, animals:[{id, last_interval:0}]}]"
                  "（yard_id 是**字符串**，设备端拿对象键当 id）；收获 = [{yard_id, animals:[动物ID…]}]",
    "animals": "兽栏里的动物数组：{animal_id, animal_item_id, product_status, last_feed_time, left_time}；"
               "animal_item_id 是**物种**（104001 母鸡），要顺着它查配置才知道产物与饲料",
    "animal_id": "动物**实例** ID（服务端分配，唯一）",
    "animal_item_id": "物种 ID（104xxx）。两处含义要分清："
                      "①动物配置里它指向**产物**（104001 母鸡 → 202001 鸡蛋）；"
                      "②兽栏配置里它指向**能养的物种**（103001 鸡舍 → 104001）",
    "product_status": "动物状态：0=DEFAULT（未产出/产出中）、1=FINISH（有产物待收）；"
                      "客户端 `PRODUCT_STATUS { DEFAULT: 0, FINISH: 1 }`。"
                      "「可喂」还要看 last_feed_time（见该字段）",
    "last_feed_time": "上次喂养时间（毫秒）。-1 = TEMP_TIME（从未喂过 → 空闲可喂）；"
                      "客户端 `getStatus()` 用它判三态：`= -1 → idle`、"
                      "`+ 产物 time_produce > now → feed(生产中)`、`否则 → harvest(待收)`",
    "feed_id": "喂养要消耗的饲料——请求里**没有这个字段**：服务端按 `产物配置.material[0]` 扣料"
               "（202001 鸡蛋 → 203001 鸡饲料×1）；扣料结果只在响应 msg 102 的 items_cost 里",
    "animal_helper": "动物助手（msg_type 423）：帮忙喂/收的访客列表；本项目尚未移植",
    "time_produce_animal": "动物产物的产出秒数（鸡 1200s／牛 3600s／猪 14400s），取动物配置指向的产物 time_produce",
}


def _label(group: str) -> str:
    base = group.split("（")[0]
    return f"{COLLECTION_LABELS.get(base, base)} {group[len(base):]}".strip()


class Catalog:
    """配置表（道具 + 建筑 + 字段术语 + 建筑产出）。加载失败时各方法安全返回空。"""

    def __init__(self, catalog_path: Path | None = None, csv_path: Path | None = None) -> None:
        self.available = False
        self.generated_at = None
        self.products: dict[int, dict] = {}
        self.buildings: dict[int, dict] = {}
        self.glossary: dict[str, str] = dict(EXTRA_FIELD_NOTES)
        self.building_products: dict[int, list[dict]] = defaultdict(list)
        #: 道具名缓存：`name()` 每次都要跑一遍占位符正则，
        #: 实测一次页面渲染会被调 11,000 次（`re.Pattern.search` 占了几十毫秒）。
        #: 配置表加载后不再变，这里按 item_id 记住结果即可。
        self._names: dict[int, str] = {}
        path = Path(catalog_path or DEFAULT_CATALOG)
        if not path.is_file():
            return
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        self.available = True
        self.source = str(path)
        self.generated_at = doc.get("generated_at")
        self.products = {int(p["item_id"]): p for p in doc.get("products") or []}
        self.buildings = {int(b["item_id"]): b for b in doc.get("buildings") or []}
        for key, text in (doc.get("runtime_field_glossary") or {}).items():
            self.glossary.setdefault(key, text)
        target_csv = Path(csv_path or DEFAULT_CSV)
        if target_csv.is_file():
            import csv as _csv

            with target_csv.open(encoding="utf-8-sig", newline="") as handle:
                for row in _csv.DictReader(handle):
                    try:
                        self.building_products[int(row["building_id"])].append(
                            {"product_id": int(row["product_id"]), "product_name": row["product_name"]}
                        )
                    except (KeyError, ValueError):
                        continue

    # --- 查询 ---
    def entry(self, item_id: object) -> dict | None:
        try:
            key = int(item_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return self.products.get(key) or self.buildings.get(key)

    def name(self, item_id: object) -> str:
        try:
            key = int(item_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return ""
        hit = self._names.get(key)
        if hit is None:
            entry = self.entry(key)
            hit = (str(entry["display_name"])
                   if entry and not PLACEHOLDER_RE.search(str(entry["display_name"])) else "")
            self._names[key] = hit
        return hit

    def raw_name(self, item_id: object) -> str:
        entry = self.entry(item_id)
        return str(entry["display_name"]) if entry else ""

    def name_state(self, item_id: object) -> str:
        entry = self.entry(item_id)
        if entry is None:
            return "missing"
        return "placeholder" if PLACEHOLDER_RE.search(str(entry["display_name"])) else "ok"

    def kind(self, item_id: object) -> str:
        try:
            key = int(item_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return "非数字"
        if key in self.products:
            return "道具"
        if key in self.buildings:
            return "建筑"
        if 100000 <= key <= 999999:
            return "未知（6 位但不在配置表）"
        return "实例 ID（服务端分配）"

    def label(self, item_id: object) -> str:
        """一行式标签：`204014 红糖` / `913003 ⚠配置表无此ID`。"""
        state = self.name_state(item_id)
        if state == "ok":
            return f"{item_id} {self.name(item_id)}"
        if state == "placeholder":
            return f"{item_id}（名字未译）"
        return f"{item_id} ⚠配置表无此ID"

    def describe(self, item_id: object) -> dict:
        entry = self.entry(item_id)
        info: dict = {"item_id": item_id, "kind": self.kind(item_id),
                      "name": self.name(item_id) or None}
        if entry:
            cfg = entry.get("raw_config") or {}
            for key in ("type", "level_unlock", "exp", "quantity", "gold_coin", "rainbow_coin",
                        "worth", "plant_cost", "time_produce", "time_build", "width", "length"):
                if key in cfg:
                    info[key] = cfg[key]
            if entry in self.buildings.values():
                made = self.building_products.get(int(item_id)) or entry.get("produced_products") or []
                if made:
                    info["products"] = made[:12]
        return info

    def search(self, keyword: str) -> list[tuple[int, str, str]]:
        hits: list[tuple[int, str, str]] = []
        for table, label in ((self.products, "道具"), (self.buildings, "建筑")):
            for item_id, entry in table.items():
                if keyword in str(entry.get("display_name") or ""):
                    hits.append((item_id, str(entry["display_name"]), label))
        return sorted(hits)


def explain_payload(payload: object, top: int = 12, title: str = "配置表解析") -> str:
    """统一入口：把响应（JSON 字符串 / 原始 HTTP 报文 / 已解析对象）交给配置表解析。

    无可解析内容时返回空串，调用方据此跳过打印（避免噪声）。
    """
    doc = payload
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else payload
        try:
            doc = json.loads(text)
        except json.JSONDecodeError:
            doc = None
            for marker in ("{", "["):
                index = text.find(marker)
                if index >= 0:
                    try:
                        doc = json.loads(text[index:])
                        break
                    except json.JSONDecodeError:
                        continue
            if doc is None:
                return ""
    lines = describe_response(doc, top=top)
    if not lines:
        return ""
    return f"\n--- {title} ---\n" + "\n".join(lines)


_CACHE: Catalog | None = None


def get_catalog(path: Path | None = None) -> Catalog:
    """进程内单例（避免每次响应都读 806KB JSON）。"""
    global _CACHE
    if _CACHE is None or (path and str(path) != getattr(_CACHE, "source", None)):
        _CACHE = Catalog(path)
    return _CACHE


def format_items(items: object, sep: str = "、") -> str:
    """把条目数组渲染成「名字×数量」。

    兼容两种形态：`[{"item_id": 204014, "count": 1}]` 与 `[{"204102": 1}]`（键即 ID）。
    """
    if not isinstance(items, list):
        return str(items)
    cat = get_catalog()
    parts: list[str] = []
    for entry in items:
        if not isinstance(entry, dict):
            parts.append(str(entry))
            continue
        item_id = entry.get("item_id") or entry.get("itemId")
        count = entry.get("count") or entry.get("number")
        if item_id is None:
            numeric = [(k, v) for k, v in entry.items()
                       if isinstance(v, (int, float)) and str(k).isdigit()]
            if len(numeric) == 1:
                item_id, count = int(numeric[0][0]), numeric[0][1]
        if item_id is None:
            continue
        parts.append(f"{cat.name(item_id) or f'ID{item_id}(?)'}×{count if count is not None else 1}")
    return sep.join(parts) or "—"


# --- 响应富化 -----------------------------------------------------------------
def collect_items(doc: object) -> dict[str, Counter]:
    """按集合分组统计「道具 ID → 数量」。"""
    grouped: dict[str, Counter] = defaultdict(Counter)

    def add(group: str, item_id: object, count: object = 1) -> None:
        try:
            key = int(item_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if key <= 0:
            return
        amount = count if isinstance(count, int) and 0 < count < 10 ** 6 else 1
        grouped[group][key] += max(amount, 1)

    def walk(node: object, group: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("items", "items_inc", "reward_items", "products_inc") and isinstance(value, list):
                    for record in value:
                        if isinstance(record, dict):
                            add(group, record.get("item_id") or record.get("itemId"),
                                record.get("count") or record.get("number") or 1)
                elif key in ITEM_KEYS:
                    add(group, value, node.get("count") or node.get("number") or 1)
                elif isinstance(value, (dict, list)):
                    walk(value, group)
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, (dict, list)):
                    walk(value, group)

    messages = doc.get("messages") if isinstance(doc, dict) else None
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            msg_type = message.get("msg_type")
            for key, value in message.items():
                if key == "msg_type" or not isinstance(value, list):
                    continue
                walk(value, f"{key}（msg_type={msg_type}）")
        return grouped
    walk(doc, "root")
    return grouped


def annotate_items(node: object, catalog: Catalog | None = None) -> object:
    """返回带 `*_name` 的副本（不改其它字段）。用于落盘/展示。"""
    cat = catalog or get_catalog()
    if isinstance(node, dict):
        out = {k: annotate_items(v, cat) for k, v in node.items()}
        for key in ITEM_KEYS:
            if key in out:
                name = cat.name(out[key])
                if name:
                    out[f"{key}_name"] = name
        if isinstance(out.get("msg_type"), int):
            semantic = MSG_TYPE_SEMANTIC.get(out["msg_type"])
            if semantic:
                out["msg_type_name"] = semantic
        return out
    if isinstance(node, list):
        return [annotate_items(v, cat) for v in node]
    return node


def collect_fields(doc: object, limit: int = 40) -> list[str]:
    """列出响应里出现的**未在术语表里**的字段名（提示可补充语义）。"""
    seen: dict[str, int] = defaultdict(int)

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(value, (dict, list)):
                    seen[key] += 1
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)
    unknown = [(k, v) for k, v in sorted(seen.items(), key=lambda kv: -kv[1])
               if k not in get_catalog().glossary and not k.endswith("_name")]
    return [f"{k}（出现 {v} 次）" for k, v in unknown[:limit]]


def describe_response(doc: object, top: int = 25, fields: bool = True) -> list[str]:
    """把「道具名 + 字段语义 + 集合语义」合成可读报告行。

    若响应里既没有可翻译的道具 ID、也没有消息块（如小程序那种简单响应），返回空列表，
    调用方据此跳过打印，避免噪声。
    """
    cat = get_catalog()
    grouped = collect_items(doc)
    messages = doc.get("messages") if isinstance(doc, dict) else None
    # 只有「有可翻译的道具 ID」或「有能识别的 msg_type」时才输出，避免简单响应产生噪声
    recognized = [m for m in (messages or [])
                  if isinstance(m, dict) and m.get("msg_type") in MSG_TYPE_SEMANTIC]
    if not grouped and not recognized:
        return []

    lines: list[str] = []
    if isinstance(doc, dict) and isinstance(doc.get("result"), int):
        lines.append(f"result={doc['result']}"
                     + (f"  error_msg={doc.get('error_msg')}" if doc.get("error_msg") else ""))

    if isinstance(messages, list) and recognized:
        kinds = [f"{m.get('msg_type')}={MSG_TYPE_SEMANTIC.get(m.get('msg_type'), '?')}"
                 for m in messages if isinstance(m, dict)]
        lines.append(f"消息块 {len(kinds)} 个：" + "  ".join(kinds[:16])
                     + ("  …" if len(kinds) > 16 else ""))

    for group in sorted(grouped, key=lambda g: -sum(grouped[g].values())):
        counter = grouped[group]
        lines.append(f"\n【{_label(group)}】{len(counter)} 种 / {sum(counter.values())} 个")
        for item_id, amount in counter.most_common(top):
            state = cat.name_state(item_id)
            mark = (cat.name(item_id) if state == "ok"
                    else f"（名字未译：{cat.raw_name(item_id)}）" if state == "placeholder"
                    else "⚠ 配置表无此 ID（疑似新道具）")
            lines.append(f"    {item_id:>8}  {mark:<26} ×{amount}")
        if len(counter) > top:
            lines.append(f"    …（还有 {len(counter) - top} 种）")

    missing = sorted({i for counter in grouped.values() for i in counter
                      if cat.name_state(i) == "missing"})
    if missing:
        lines.append(f"\n⚠ 配置表无此 ID（{len(missing)} 个，配置表快照 {cat.generated_at}）："
                     f"{missing[:20]}{' …' if len(missing) > 20 else ''}")

    if fields:
        notes = [f"    {k} = {v}" for k, v in list(cat.glossary.items())[:14]]
        if notes:
            lines.append("\n【字段语义（配置表 runtime_field_glossary + 实测补充）】")
            lines.extend(notes)
    return lines
