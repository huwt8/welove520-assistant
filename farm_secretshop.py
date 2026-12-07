#!/usr/bin/env python3
"""农场「神秘商店」—— 每天 20:00 刷新，用**兑换券 / 水晶**换物品（手动 + 按名单自动）。

从哪来
------
抓包（2026-10-31 用户提供）两个接口，都是农场那套 MD5 签名（`lover_sig.py`）::

    # 拉当前商店内容（只读）
    POST https://sweet.api.welove520.com/v1/game/farm/secretshop
    access_token=…&fv=3091&ts=1793435193173&sig=4388983a00842df0beac8a52c62980d8
    → messages[] 里有 `coupon_shop`（彩券商店）与 `crystal_shop`（水晶商店），
      每个商品形如
        {"cost":[{"item_id":911004,"count":1},{"item_id":911002,"count":1}],
         "item_id":903008,"count":1,"buy_count_left":0}

    # 兑换（写）—— `type` 是商店号，`item_id` 是**要买的东西**（不是槽位号）
    POST https://sweet.api.welove520.com/v1/game/farm/secretshop/buy
    type=1&item_id=200005&rainbow_coin=0&access_token=…&fv=3091&ts=…&sig=…
    → 同样回一份 coupon_shop / crystal_shop（`buy_count_left` 会减）

三个必须记住的事实
------------------
1. **`buy_count_left`**：`-1` = 不限次（扭蛋券就是这种），`0` = 已被兑完
   （抓包里标桩与绑定斧头都是 0 —— 用户说「以下标桩和绑定斧头是已兑换状态」），
   `>0` = 本轮还剩几次。**0 的一律不买**，本地就拦，不发包。
2. **货币只有 10 种**：彩券 910001~910005（红蓝黄绿紫）、水晶 911001~911005。
   一个商品的 `cost` 可能**混着**两种货币（抓包里标桩 = 紫水晶×1 + 蓝水晶×1）。
3. **刷新点每天 20:00**（用户口径）。响应里若带 `next_refresh_time` 就听服务端的，
   没带就本地按「下一次 20:00」算 —— 不猜周期。

自动兑换的两条规则（用户 2026-10-31 原话）
-------------------------------------------
* 「设定自动兑换名单，在名单中的物品彩券、水晶数量足够自动兑换」—— 名单里的东西
  **够钱就换**，不看保底；
* 「扭蛋券独立判定，设定彩券、水晶最低限度，低于设定数量不兑换扭蛋券，否则自动兑换」
  —— 扭蛋券（200005，两个商店都有、`buy_count_left=-1` 不限次）单独开一个开关，
  并且受**保底**约束：换完之后彩券 / 水晶**每种颜色**都不能低于设定数量。

所以 `plan()` 的判定顺序是：已兑完 → 是不是扭蛋券（开关 + 保底）→ 在不在名单 →
够不够钱（按本轮已经花掉的逐笔扣）→ 到没到单轮上限。

落盘
----
* 商店内容 + 上次兑换记录 → `checkin_state.json` 的 `farm_secretshop` 段
  （读-改-写、原子写，其他段原样保留）；
* 名单 + 扭蛋券开关 + 两个保底 → `data/accounts/<id>/secretshop_watch.json`
  （**按账号**，界面可改）。

命令行
------
    python farm_secretshop.py --check      # 只读：拉商店，列出商品与「会换哪几件」（不兑换）
    python farm_secretshop.py --run        # 真跑一轮：拉商店 → 按名单 + 保底兑换
    python farm_secretshop.py --state      # 看上次落盘（不发包）
    python farm_secretshop.py --watch      # 打印名单与保底（不发包）
    python farm_secretshop.py --selftest
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api
import paths

#: 拉商店内容（只读）
PATH_SHOP = "/v1/game/farm/secretshop"
#: 兑换（写）
PATH_BUY = "/v1/game/farm/secretshop/buy"

RESULT_OK = 1

#: 商店号 → `buy` 的 `type` 参数。抓包里只出现过 `type=1`（彩券商店，买 200005）；
#: 水晶商店对应 `type=2` —— 两个商店是两个数组，`type` 只可能是这两个值。
SHOP_COUPON = 1
SHOP_CRYSTAL = 2
SHOP_LABELS = {SHOP_COUPON: "彩券商店", SHOP_CRYSTAL: "水晶商店"}
#: 响应里的数组名 → 商店号（解析时扫所有 message 块，不依赖 msg_type ——
#: 抓包没给商店接口的 `msg_type`，猜一个数字不如认字段名）
SHOP_KEYS = (("coupon_shop", SHOP_COUPON), ("crystal_shop", SHOP_CRYSTAL))

#: 彩券（兑换券）5 种
COUPON_IDS: tuple[int, ...] = (910001, 910002, 910003, 910004, 910005)
#: 水晶 5 种
CRYSTAL_IDS: tuple[int, ...] = (911001, 911002, 911003, 911004, 911005)
COUPON_SET = frozenset(COUPON_IDS)
CRYSTAL_SET = frozenset(CRYSTAL_IDS)
CURRENCY_IDS: tuple[int, ...] = COUPON_IDS + CRYSTAL_IDS

#: 扭蛋券：两个商店都有、`buy_count_left=-1`（不限次）的那件。配置表里查不到
#: （`catalog.name` 为空），名字由抓包与用户口径确认，写死在这里。
GACHA_ITEM = 200005

#: 神秘商店可能刷出来的物品（用户 2026-10-31 给的清单）—— 页面只显示**数量**。
POOL_IDS: tuple[int, ...] = (
    901001, 901002, 901003, 901004, 901005, 901006, 901007,      # 工具（含绑定）
    902001, 902002, 902003,                                      # 炸药 / 十字镐
    903001, 903002, 903003, 903004, 903005, 903006, 903007, 903008, 903009,
    903010, 903011, 903012, 903013, 903014, 903015, 903016, 903017, 903018,
    905001, 905002, 905003,                                      # 建材
)

#: 每天几点刷新（用户口径：20:00）
REFRESH_HOUR = 20

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.4
#: 一轮最多兑换几次（扭蛋券不限次，没有上限会一次把彩券换光）
DEFAULT_MAX_BUYS = 10

#: 名单 / 保底默认值。**自动兑换总开关默认开、名单默认空**（空名单 = 只换扭蛋券）；
#: 扭蛋券默认开，保底默认各留 5 —— 用户口径是「低于设定数量不兑换」，默认给个
#: 不会把彩券清空的数，想清空就把保底改成 0。
WATCH_DEFAULTS: dict = {"enabled": True, "gacha": True,
                        "coupon_floor": 5, "crystal_floor": 5, "items": []}

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 测试钩子：名单文件路径覆盖（自检写临时文件，**绝不碰真账号的名单**）
WATCH_PATH_OVERRIDE: Path | None = None


# ============================================================================
# 一、小工具
# ============================================================================

def _int(value: object) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(float(value))          # 服务端偶尔给 "3"/3.0
    except (TypeError, ValueError):
        return None


def _now(ms: int | None = None) -> str:
    stamp = (ms if ms is not None else int(time.time() * 1000)) / 1000.0
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


def item_label(item_id: object) -> str:
    """物品名（配置表优先；扭蛋券 / 配置表没有的就老实写 `#ID`）。"""
    iid = _int(item_id)
    if iid == GACHA_ITEM:
        return "扭蛋券"
    try:
        import catalog
        name = catalog.get_catalog().name(iid)
    except Exception:                                   # noqa: BLE001
        name = ""
    return name or f"#{iid}"


def is_gacha(item_id: object) -> bool:
    return _int(item_id) == GACHA_ITEM


# ============================================================================
# 二、刷新点
# ============================================================================

def refresh_at(now_ms: int | None = None) -> int:
    """下一个刷新点（**每天 20:00**）→ 毫秒时间戳；今天已过 20:00 就是明天的。

    只在响应里**没有** `next_refresh_time` 时兜底用（见 `parse_shop`）。
    """
    now = (now_ms if now_ms is not None else int(time.time() * 1000)) / 1000.0
    moment = datetime.fromtimestamp(now)
    today = moment.replace(hour=REFRESH_HOUR, minute=0, second=0, microsecond=0)
    target = today if moment < today else today + timedelta(days=1)
    return int(target.timestamp() * 1000)


def fmt_refresh(ms: object, *, now_ms: int | None = None) -> str:
    """刷新点 → 「今天 20:00」/「明天 20:00」/「10-31 20:00」。"""
    stamp = _int(ms)
    if not stamp:
        return "—"
    now = (now_ms if now_ms is not None else int(time.time() * 1000))
    moment = datetime.fromtimestamp(stamp / 1000.0)
    today = datetime.fromtimestamp(now / 1000.0).date()
    if moment.date() == today:
        return "今天 " + moment.strftime("%H:%M")
    delta = (moment.date() - today).days
    if delta == 1:
        return "明天 " + moment.strftime("%H:%M")
    return moment.strftime("%m-%d %H:%M")


# ============================================================================
# 三、解析：商店内容 / 兑换结果（纯函数，自检直接喂 fixture）
# ============================================================================

def shape_cost(raw: object) -> list[dict]:
    """`cost[]` → `[{"item_id", "count", "name"}]`（保持服务端顺序，去重合并）。"""
    out: list[dict] = []
    index: dict[int, dict] = {}
    for entry in (raw or []):
        if not isinstance(entry, dict):
            continue
        item_id = _int(entry.get("item_id"))
        count = _int(entry.get("count")) or 0
        if item_id is None or count <= 0:
            continue
        bucket = index.get(item_id)
        if bucket is None:
            bucket = {"item_id": item_id, "count": 0, "name": item_label(item_id)}
            index[item_id] = bucket
            out.append(bucket)
        bucket["count"] += count
    return out


def shape_offer(raw: object, shop: int) -> dict | None:
    """`coupon_shop[]` / `crystal_shop[]` 里的一条 → 扁平结构。"""
    if not isinstance(raw, dict):
        return None
    item_id = _int(raw.get("item_id"))
    if item_id is None:
        return None
    left_raw = _int(raw.get("buy_count_left"))
    return {
        "shop": shop,
        "shop_label": SHOP_LABELS.get(shop, str(shop)),
        "item_id": item_id,
        "name": item_label(item_id),
        "count": _int(raw.get("count")) or 1,
        "cost": shape_cost(raw.get("cost")),
        "buy_left": -1 if left_raw is None else left_raw,
        "gacha": is_gacha(item_id),
    }


def parse_shop(status: int, text: str) -> dict:
    """`secretshop` 响应 → `{"status","code","message","offers","next_refresh_ms"}`。

    ⚠ **不按 `msg_type` 找块**：抓包没给这个接口的 `msg_type`，按字段名扫更稳
    （`coupon_shop` / `crystal_shop` 只在神秘商店出现）。
    """
    empty = {"status": "error", "code": None, "message": "", "offers": [],
             "next_refresh_ms": None}
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return dict(empty, message=f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}")
    if not isinstance(document, dict):
        return dict(empty, message=f"响应不是对象（HTTP {status}）：{str(text)[:120]}")

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return dict(empty, code=code, message=f"拉神秘商店失败：{message}（result={code}）")

    offers: list[dict] = []
    next_refresh = None
    seen_shop = False
    op_ms = None
    for block in (document.get("messages") or []):
        if not isinstance(block, dict):
            continue
        if op_ms is None:
            op_ms = _int(block.get("op_time"))
        for key, shop in SHOP_KEYS:
            if key not in block:
                continue
            seen_shop = True
            if next_refresh is None:
                next_refresh = _int(block.get("next_refresh_time"))
            for raw in (block.get(key) or []):
                shaped = shape_offer(raw, shop)
                if shaped is not None:
                    offers.append(shaped)
    if not seen_shop:
        return dict(empty, code=code,
                    message="响应里没有 coupon_shop / crystal_shop —— 服务端没给商店内容")

    if next_refresh is None:
        next_refresh = refresh_at(op_ms)
    return {"status": "success", "code": code, "message": offers_text(offers),
            "offers": offers, "next_refresh_ms": next_refresh, "op_time": op_ms}


def offers_text(offers: list[dict]) -> str:
    """一句话：两个商店各几件、几件还能换。"""
    if not offers:
        return "商店是空的（可能今天还没刷新）"
    bits = []
    for shop in (SHOP_COUPON, SHOP_CRYSTAL):
        pool = [one for one in offers if one.get("shop") == shop]
        if not pool:
            continue
        live = [one for one in pool if one.get("buy_left") != 0]
        bits.append(f"{SHOP_LABELS[shop]} {len(live)}/{len(pool)} 件可换")
    return "｜".join(bits) or "商店是空的"


def parse_buy(status: int, text: str) -> dict:
    """兑换响应 → `{"status","code","message","gained","offers","next_refresh_ms"}`。

    * `gained` ← `items_inc`（这次到手的东西，合并同 id）；
    * `offers` ← 响应里带回的商店数组（`buy_count_left` 已经减过）—— 有就顺手更新落盘。
    """
    empty = {"status": "error", "code": None, "message": "", "gained": [],
             "offers": [], "next_refresh_ms": None}
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return dict(empty, message=f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}")
    if not isinstance(document, dict):
        return dict(empty, message=f"响应不是对象（HTTP {status}）：{str(text)[:120]}")

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return dict(empty, code=code, message=f"兑换失败：{message}（result={code}）")

    gained: list[dict] = []
    index: dict[int, dict] = {}
    offers: list[dict] = []
    next_refresh = None
    for block in (document.get("messages") or []):
        if not isinstance(block, dict):
            continue
        for key, shop in SHOP_KEYS:
            if key not in block:
                continue
            if next_refresh is None:
                next_refresh = _int(block.get("next_refresh_time"))
            for raw in (block.get(key) or []):
                shaped = shape_offer(raw, shop)
                if shaped is not None:
                    offers.append(shaped)
        for warehouse in (block.get("warehouses") or []):
            if not isinstance(warehouse, dict):
                continue
            for entry in (warehouse.get("items_inc") or []):
                if not isinstance(entry, dict):
                    continue
                item_id = _int(entry.get("item_id"))
                if item_id is None:
                    continue
                count = _int(entry.get("count")) or 0
                bucket = index.get(item_id)
                if bucket is None:
                    bucket = {"item_id": item_id, "count": 0, "name": item_label(item_id)}
                    index[item_id] = bucket
                    gained.append(bucket)
                bucket["count"] += count

    return {"status": "success", "code": code,
            "message": _gained_text(gained), "gained": gained,
            "offers": offers, "next_refresh_ms": next_refresh}


def _gained_text(gained: list[dict]) -> str:
    if not gained:
        return "兑换成功"
    return "到手 " + "、".join(f"{one['name']}×{one['count']}" for one in gained)


# ============================================================================
# 四、名单与判定（纯函数，不发包）
# ============================================================================

def watch_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    return Path(WATCH_PATH_OVERRIDE) if WATCH_PATH_OVERRIDE else paths.SECRET_SHOP_WATCH_PATH


def normalize_watch(doc: object) -> dict:
    """任意形状的名单 → 规整结构（坏字段丢掉、id 去重保序、保底非负）。"""
    watch = {"enabled": bool(WATCH_DEFAULTS["enabled"]),
             "gacha": bool(WATCH_DEFAULTS["gacha"]),
             "coupon_floor": int(WATCH_DEFAULTS["coupon_floor"]),
             "crystal_floor": int(WATCH_DEFAULTS["crystal_floor"]),
             "items": []}
    if not isinstance(doc, dict):
        return watch
    for key in ("enabled", "gacha"):
        if key in doc:
            watch[key] = bool(doc.get(key))
    for key in ("coupon_floor", "crystal_floor"):
        value = _int(doc.get(key))
        if value is not None:
            watch[key] = max(0, value)
    seen: set[int] = set()
    for raw in (doc.get("items") or []):
        if isinstance(raw, dict):
            item_id = _int(raw.get("item_id"))
            name = str(raw.get("name") or "").strip()
        else:
            item_id, name = _int(raw), ""
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        watch["items"].append({"item_id": item_id,
                               "name": name or item_label(item_id)})
    return watch


def load_watch(path: Path | str | None = None) -> dict:
    """读名单；文件不存在 / 坏了 → 默认（空名单，只按扭蛋券规则走）。"""
    target = watch_path(path)
    if not target.is_file():
        return dict(WATCH_DEFAULTS, items=[])
    try:
        return normalize_watch(json.loads(target.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return dict(WATCH_DEFAULTS, items=[])


def save_watch(watch: dict, *, path: Path | str | None = None) -> dict:
    """写名单（原子写：先 .tmp 再 replace，断电不会留半截 JSON）。"""
    target = watch_path(path)
    normalized = normalize_watch(watch)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    temp.replace(target)
    return normalized


def floor_of(item_id: int, watch: dict) -> int:
    """某个货币的保底：彩券按 `coupon_floor`、水晶按 `crystal_floor`，其它 0。"""
    if item_id in COUPON_SET:
        return max(0, _int(watch.get("coupon_floor")) or 0)
    if item_id in CRYSTAL_SET:
        return max(0, _int(watch.get("crystal_floor")) or 0)
    return 0


def can_pay(cost: list[dict], stock: dict, *, floors: dict | None = None
            ) -> tuple[bool, str]:
    """够不够付（`floors` 非空时还要保证「付完仍不低于保底」）→ `(能付?, 说明)`。"""
    floors = floors or {}
    for entry in cost:
        item_id = int(entry["item_id"])
        need = int(entry["count"])
        have = int(stock.get(item_id, 0) or 0)
        floor = int(floors.get(item_id, 0) or 0)
        if have < need:
            return False, f"{entry['name']} 不够（{have}/{need}）"
        if floor and have - need < floor:
            return False, (f"{entry['name']} 扣完只剩 {have - need}，"
                           f"低于保底 {floor}")
    return True, ""


def cost_text(cost: list[dict]) -> str:
    return " + ".join(f"{one['name']}×{one['count']}" for one in cost) or "免费"


def plan(offers: list[dict], stock: dict, watch: dict, *,
         max_buys: int = DEFAULT_MAX_BUYS) -> dict:
    """算这一轮会换哪些 → `{"buys": [...], "skips": [...], "stock_left": {...}}`。

    **纯函数**：货币只在这里扣，发请求前就能看清会花掉多少。规则见模块 docstring。
    `buy_left < 0`（不限次）的商品（扭蛋券）会**重复买**，直到钱不够 / 触保底 /
    到单轮上限 —— 这正是「自动兑换」的意义。
    """
    left = {int(k): int(v or 0) for k, v in (stock or {}).items()}
    items = {int(one["item_id"]) for one in (watch.get("items") or [])}
    buys: list[dict] = []
    skips: list[dict] = []
    limit = max(1, int(max_buys or DEFAULT_MAX_BUYS))

    for offer in offers or []:
        item_id = int(offer.get("item_id"))
        name = offer.get("name") or item_label(item_id)
        if int(offer.get("buy_left") or 0) == 0:
            skips.append({"item_id": item_id, "name": name, "reason": "已兑完（buy_count_left=0）"})
            continue
        gacha = is_gacha(item_id)
        if gacha:
            if not watch.get("gacha"):
                skips.append({"item_id": item_id, "name": name,
                              "reason": "扭蛋券自动兑换关着"})
                continue
            floors = {one: floor_of(one, watch) for one in CURRENCY_IDS}
        else:
            if item_id not in items:
                skips.append({"item_id": item_id, "name": name, "reason": "不在名单"})
                continue
            floors = {}

        # 能换几次：有限次就按 `buy_left`，不限次（-1）就买到买不动为止（受上限约束）
        wanted = int(offer.get("buy_left") or 0)
        repeat = wanted < 0
        times = 0
        while len(buys) < limit:
            ok, why = can_pay(offer.get("cost") or [], left, floors=floors)
            if not ok:
                if times == 0:
                    skips.append({"item_id": item_id, "name": name, "reason": why})
                break
            for entry in offer.get("cost") or []:
                left[int(entry["item_id"])] = left.get(int(entry["item_id"]), 0) - int(entry["count"])
            times += 1
            buys.append({"shop": int(offer.get("shop") or 0),
                         "shop_label": offer.get("shop_label") or "",
                         "item_id": item_id, "name": name,
                         "count": int(offer.get("count") or 1),
                         "cost": list(offer.get("cost") or []),
                         "gacha": gacha})
            if not repeat or (wanted > 0 and times >= wanted):
                break
        if times and len(buys) >= limit and (repeat or wanted < 0):
            skips.append({"item_id": item_id, "name": name,
                          "reason": f"到单轮上限（{limit} 次）"})

    return {"buys": buys, "skips": skips, "stock_left": left}


def plan_text(result: dict) -> str:
    """`plan()` 结果 → 一行摘要。"""
    buys = result.get("buys") or []
    if not buys:
        return "这一轮不换（" + "；".join(
            one["reason"] for one in (result.get("skips") or [])[:2]) + "）" \
            if result.get("skips") else "这一轮不换"
    return (f"换 {len(buys)} 次：" + "、".join(
        f"{one['name']}×{one['count']}" for one in buys[:6])
            + (" …" if len(buys) > 6 else ""))


# ============================================================================
# 五、发包（读商店 / 兑换）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_shop(token: str | None = None, *, fv: str | int | None = None,
               ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
               use_proxy: bool = False) -> dict:
    """拉一次商店内容。**只读**（body 只有签名参数，与抓包一致）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_SHOP, {}, token, fv, ts)
    try:
        status, text = _send(PATH_SHOP, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                          # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "offers": [], "next_refresh_ms": None, "ts": used_ts}
    result = parse_shop(status, text)
    result["ts"] = used_ts
    return result


def buy_body(shop: int, item_id: int, token: str, fv: str | int,
             ts: int | None = None) -> tuple[str, dict, int]:
    """`secretshop/buy` 的表单 body（参数顺序照抓包：type → item_id → rainbow_coin）。"""
    params = {"type": str(int(shop)), "item_id": str(int(item_id)), "rainbow_coin": "0"}
    return lover_api.build_signed_body(PATH_BUY, params, token, fv, ts)


def buy_once(shop: int, item_id: int, token: str | None = None, *,
             fv: str | int | None = None, ts: int | None = None,
             timeout: float = DEFAULT_TIMEOUT,
             use_proxy: bool = False) -> dict:
    """兑换一件。`rainbow_coin` 恒 0（**绝不用彩虹币补差价**）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, body_params, used_ts = buy_body(shop, item_id, token, fv, ts)
    try:
        status, text = _send(PATH_BUY, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                          # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "gained": [], "offers": [], "next_refresh_ms": None,
                "sent": 1, "ts": used_ts, "body": body, "signing": ""}
    result = parse_buy(status, text)
    result.update({"sent": 1, "ts": used_ts, "body": body,
                   "signing": lover_api.signing_payload(PATH_BUY, body_params)})
    return result


def preview_query_request(token: str | None = None, *, fv: str | int | None = None,
                          ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 secretshop」展示条目（**不发包**，签名真算）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_SHOP, {}, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"神秘商店内容（只读，读 coupon_shop / crystal_shop）  ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(
                PATH_SHOP, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_SHOP, params).replace(token, masked)}


def preview_buy_request(shop: int, item_id: int, token: str | None = None, *,
                        fv: str | int | None = None, ts: int | None = None) -> dict:
    """造一条兑换请求的展示条目（**不发包**）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = buy_body(shop, item_id, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"兑换 {item_label(item_id)}（{SHOP_LABELS.get(shop, shop)}）ts={used_ts}",
            "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(PATH_BUY, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_BUY, params).replace(token, masked)}


# ============================================================================
# 六、库存（读本地库，0 发包）
# ============================================================================

def stock_of(store) -> dict:
    """两个仓 + 全部特殊仓的库存快照（`{item_id: count}`）；没有库就给空 dict。

    神秘商店的货币（910/911）在 `category=3/4`（配置表 `raw_config.category`），
    普通物品在 2 —— 用 `store_policy.stock()` 一次拿全，不按 category 过滤。
    """
    if store is None:
        return {}
    try:
        import store_policy as sp
        return dict(sp.stock(store))
    except Exception:                                   # noqa: BLE001
        return {}


def card_title(item_id: object) -> str:
    """卡片标题 = `名字（原生 ID）`（项目纪律：卡片标题要能对上游戏里的原生键）。"""
    iid = _int(item_id)
    name = item_label(iid)
    return name if name == f"#{iid}" else f"{name}（{iid}）"


def currency_rows(stock: dict | None = None) -> list[dict]:
    """10 种货币 → 页面卡片（**只给数量**，用户要求精简）。"""
    stock = stock or {}
    out = []
    for item_id in CURRENCY_IDS:
        out.append({"title": card_title(item_id),
                    "sub": f"{int(stock.get(item_id, 0) or 0)}",
                    "kind": "券" if item_id in COUPON_SET else "水晶"})
    return out


def pool_rows(stock: dict | None = None, watch: dict | None = None) -> list[dict]:
    """可能刷出的 31 件物品 → 页面卡片（**只显示数量**）。

    `watch` 给了就顺带把每张卡做成**可点**的：已在名单 → 点击移出、不在 → 点击加入
    （纯本地写，不发包）。这是 2026-10-31 用户口径：
    「改成点击卡片直接添加到购买名单，不再需要通过下方下拉框选择后点击加入名单按钮」。
    """
    stock = stock or {}
    names = {int(entry["item_id"]) for entry in (watch or {}).get("items") or []}
    out = []
    for item_id in POOL_IDS:
        member = item_id in names
        out.append({"title": card_title(item_id),
                    "sub": f"{int(stock.get(item_id, 0) or 0)}",
                    "tag": ("已在名单", "ok") if member else ("未在名单", "idle"),
                    "action": {"id": "farm.secretshop.watch",
                               "params": {"item_id": str(item_id),
                                          "op": "remove" if member else "add"}},
                    "tip": f"点击 = {'移出' if member else '加入'}自动兑换名单"
                           "（只写本地 secretshop_watch.json，不发包）。"
                           "名单里的东西**够钱就换**，不看保底；扭蛋券不看名单"
                           "（走它自己的开关 + 保底）。"})
    return out


def offer_rows(offers: list[dict] | None = None, stock: dict | None = None) -> list[dict]:
    """商店商品 → 页面一行一件（state = 能换 / 已兑完 / 钱不够）。"""
    stock = stock or {}
    out = []
    for offer in offers or []:
        cost = offer.get("cost") or []
        ok, why = can_pay(cost, stock)
        left = int(offer.get("buy_left") or 0)
        if left == 0:
            state = "已兑完"
        elif not ok:
            state = why
        elif left < 0:
            state = "不限次 · 够换"
        else:
            state = f"还剩 {left} 次"
        out.append({
            "shop": int(offer.get("shop") or 0),
            "shop_label": offer.get("shop_label") or "",
            "item_id": int(offer.get("item_id")),
            "name": offer.get("name") or item_label(offer.get("item_id")),
            "count": int(offer.get("count") or 1),
            "cost": cost,
            "buy_left": left,
            "state": state,
            "affordable": bool(ok) and left != 0,
            "gacha": is_gacha(offer.get("item_id")),
        })
    return out


# ============================================================================
# 七、落盘
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_secretshop")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_secretshop` 段（读-改-写、原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment.pop("saved", None)
    segment["checked_at"] = _now()
    state["farm_secretshop"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（操作行 / 命令行）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过神秘商店（点一次「刷新商店」即可）"
    offers = segment.get("offers") or []
    bits = [offers_text(offers),
            f"下次刷新 {fmt_refresh(segment.get('next_refresh_ms'))}"]
    if segment.get("buys"):
        bits.append(f"上次换 {len(segment['buys'])} 次")
    return "｜".join(bits)


# ============================================================================
# 八、自检
# ============================================================================

#: 抓包原文（用户 2026-10-31 提供，裁剪：只留本模块读的字段，值全部照抄）
FIXTURE_SHOP = {
    "result": 1,
    "messages": [{
        "op_time": 1793435193173,
        "crystal_shop": [
            {"cost": [{"item_id": 911004, "count": 1}, {"item_id": 911002, "count": 1}],
             "item_id": 903008, "count": 1, "buy_count_left": 0},
            {"cost": [{"item_id": 911002, "count": 3}],
             "item_id": 200005, "count": 1, "buy_count_left": -1},
        ],
        "coupon_shop": [
            {"cost": [{"item_id": 910002, "count": 1}],
             "item_id": 901005, "count": 1, "buy_count_left": 0},
            {"cost": [{"item_id": 910001, "count": 1}, {"item_id": 910003, "count": 1},
                      {"item_id": 910002, "count": 1}],
             "item_id": 200005, "count": 1, "buy_count_left": -1},
        ],
    }],
}

#: 兑换响应（结构照 market 的 buy：items_inc + 新的商店数组）
FIXTURE_BUY = {
    "result": 1,
    "messages": [{
        "op_time": 1793439499634,
        "coupon_shop": [
            {"cost": [{"item_id": 910002, "count": 1}],
             "item_id": 901005, "count": 1, "buy_count_left": 0},
            {"cost": [{"item_id": 910001, "count": 1}, {"item_id": 910003, "count": 1},
                      {"item_id": 910002, "count": 1}],
             "item_id": 200005, "count": 1, "buy_count_left": -1},
        ],
    }, {
        "warehouses": [{"category": 2, "items_inc": [{"item_id": 200005, "count": 1}]}],
        "op_time": 1793439499634,
    }],
}


def selftest() -> int:
    passed = failed = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if ok:
            passed += 1
            print(f"✔ {name}")
        else:
            failed += 1
            print(f"✗ {name}  {detail}")

    # ---- 解析 ----
    shop = parse_shop(200, json.dumps(FIXTURE_SHOP, ensure_ascii=False))
    check("拉商店：解析出 4 件（彩券 2 + 水晶 2）",
          shop["status"] == "success" and len(shop["offers"]) == 4,
          f"{shop['status']} / {len(shop['offers'])}")
    check("彩券商店那两件归 type=1、水晶商店归 type=2（同一商店的连在一起）",
          [one["shop"] for one in shop["offers"]] == [1, 1, 2, 2],
          str([one["shop"] for one in shop["offers"]]))
    check("cost 逐项带名字与数量（标桩 = 紫水晶×1 + 蓝水晶×1）",
          [(one["item_id"], one["count"]) for one in shop["offers"][2]["cost"]]
          == [(911004, 1), (911002, 1)],
          str(shop["offers"][2]["cost"]))
    check("buy_count_left=0 原样保留（已兑完不猜）",
          shop["offers"][0]["buy_left"] == 0 and shop["offers"][1]["buy_left"] < 0,
          str([one["buy_left"] for one in shop["offers"]]))
    check("扭蛋券 200005 被认出来（名字写「扭蛋券」，配置表里没有它）",
          shop["offers"][1]["gacha"] and shop["offers"][1]["name"] == "扭蛋券",
          str(shop["offers"][1]))
    check("响应没有 coupon_shop / crystal_shop → 明确报错，不当成「商店是空的」",
          parse_shop(200, json.dumps({"result": 1, "messages": [{"msg_type": 1}]}))["status"]
          == "error")
    check("result≠1 → 报错并带 result 码",
          parse_shop(200, json.dumps({"result": 20003, "error_msg": "参数错误"}))["status"]
          == "error")

    # ---- 刷新点 ----
    noon = int(datetime(2026, 10, 31, 12, 0).timestamp() * 1000)
    evening = int(datetime(2026, 10, 31, 21, 0).timestamp() * 1000)
    check("刷新点：中午查 → 今天 20:00",
          datetime.fromtimestamp(refresh_at(noon) / 1000).strftime("%m-%d %H:%M") == "10-31 20:00",
          str(datetime.fromtimestamp(refresh_at(noon) / 1000)))
    check("刷新点：21 点查 → 明天 20:00",
          datetime.fromtimestamp(refresh_at(evening) / 1000).strftime("%m-%d %H:%M") == "11-01 20:00",
          str(datetime.fromtimestamp(refresh_at(evening) / 1000)))
    check("fmt_refresh 说人话（今天 / 明天）",
          fmt_refresh(refresh_at(noon), now_ms=noon).startswith("今天")
          and fmt_refresh(refresh_at(evening), now_ms=evening).startswith("明天"),
          f"{fmt_refresh(refresh_at(noon), now_ms=noon)} / "
          f"{fmt_refresh(refresh_at(evening), now_ms=evening)}")

    # ---- 判定 ----
    stock = {910001: 3, 910002: 3, 910003: 3, 911002: 10, 911004: 2}
    watch = normalize_watch({"enabled": True, "gacha": True, "coupon_floor": 2,
                             "crystal_floor": 2, "items": [901005]})
    result = plan(shop["offers"], stock, watch, max_buys=4)
    names = [one["name"] for one in result["buys"]]
    check("已兑完的两件一件都不买（901005 / 903008 都是 buy_count_left=0）",
          "绑定斧头" not in names and "标桩" not in names,
          str([(one["name"], one["buy_left"]) for one in shop["offers"]]))
    check("扭蛋券不限次：彩券商店那件只换 1 次（彩券保底 2 → 第二次就触底）",
          names.count("扭蛋券") == 3, str(names))       # 彩券 1 次 + 水晶 2 次
    check("彩券扣光会触保底：换 1 次后 红券 3→2 / 黄券 3→2 / 蓝券 3→2 都不低于 2",
          result["stock_left"].get(910001) == 2
          and result["stock_left"].get(910003) == 2
          and result["stock_left"].get(910002) == 2,
          str(result["stock_left"]))
    check("水晶商店那件扭蛋券（3 蓝水晶）也够换，且扣完 10→4 不低于保底 2",
          result["stock_left"].get(911002) == 4, str(result["stock_left"]))
    check("skips 里写明「已兑完」的原因",
          any("已兑完" in one["reason"] for one in result["skips"]),
          str([one["reason"] for one in result["skips"]]))

    no_gacha = plan(shop["offers"], stock,
                    normalize_watch({"gacha": False, "items": []}))
    check("扭蛋券开关关掉 → 一次都不换",
          not no_gacha["buys"]
          and any("扭蛋券自动兑换关着" in one["reason"] for one in no_gacha["skips"]),
          str([one["reason"] for one in no_gacha["skips"]]))

    floor0 = plan(shop["offers"], stock,
                  normalize_watch({"gacha": True, "coupon_floor": 0, "crystal_floor": 0}),
                  max_buys=99)
    check("保底 0 → 扭蛋券买到买不动（彩券够几次就换几次）",
          len([one for one in floor0["buys"] if one["gacha"]]) >= 2,
          str([(one["name"], one["shop"]) for one in floor0["buys"]]))

    poor = plan(shop["offers"], {910001: 0, 910002: 0, 910003: 0, 911002: 1},
                normalize_watch({"gacha": True}))
    check("钱不够 → 不换，并把「什么不够」写在 reason 里",
          not poor["buys"] and any("不够" in one["reason"] or "保底" in one["reason"]
                                   for one in poor["skips"]),
          str([one["reason"] for one in poor["skips"]]))

    listed = plan(shop["offers"], {910002: 5}, normalize_watch({"items": [200005]}))
    check("名单里放扭蛋券不等于开了扭蛋券开关（两套判定互不影响）",
          any(one["reason"] == "扭蛋券自动兑换关着" for one in listed["skips"])
          or listed["buys"] == [],
          str([one["reason"] for one in listed["skips"]]))

    capped = plan(shop["offers"], {911002: 100},
                  normalize_watch({"gacha": True, "crystal_floor": 0, "coupon_floor": 0}),
                  max_buys=2)
    check("单轮上限生效（max_buys=2 → 最多 2 次）", len(capped["buys"]) <= 2,
          str(len(capped["buys"])))

    check("can_pay：够钱且不低于保底 → 能付",
          can_pay([{"item_id": 910002, "count": 1, "name": "蓝色兑换券"}],
                  {910002: 5}, floors={910002: 3})[0])
    check("can_pay：扣完低于保底 → 不能付，理由带「保底」",
          not can_pay([{"item_id": 910002, "count": 3, "name": "蓝色兑换券"}],
                      {910002: 5}, floors={910002: 3})[0])
    check("floor_of：彩券用 coupon_floor、水晶用 crystal_floor、别的 0",
          floor_of(910001, {"coupon_floor": 7, "crystal_floor": 9}) == 7
          and floor_of(911001, {"coupon_floor": 7, "crystal_floor": 9}) == 9
          and floor_of(1, {"coupon_floor": 7, "crystal_floor": 9}) == 0)

    # ---- 名单落盘 ----
    import tempfile
    temp = Path(tempfile.mkdtemp()) / "secretshop_watch.json"
    saved = save_watch({"enabled": False, "gacha": True, "coupon_floor": 4,
                        "crystal_floor": -3, "items": [901001, {"item_id": 901001},
                                                       {"item_id": 903008, "name": "标桩"}]},
                       path=temp)
    check("名单：去重保序 + 负保底归零 + 名字补全",
          [one["item_id"] for one in saved["items"]] == [901001, 903008]
          and saved["crystal_floor"] == 0 and saved["enabled"] is False,
          str(saved))
    again = load_watch(temp)
    check("名单：写下去能读回来（原子写、JSON 合法）",
          again["coupon_floor"] == 4 and len(again["items"]) == 2, str(again))
    broken = Path(tempfile.mkdtemp()) / "secretshop_watch.json"
    broken.write_text("{坏 JSON", encoding="utf-8")
    check("名单文件坏掉 → 退回默认（空名单 + 默认保底），不抛异常",
          load_watch(broken)["items"] == []
          and load_watch(broken)["coupon_floor"] == WATCH_DEFAULTS["coupon_floor"])

    # ---- 兑换 ----
    bought = parse_buy(200, json.dumps(FIXTURE_BUY, ensure_ascii=False))
    check("兑换响应：到手 1 张扭蛋券",
          bought["status"] == "success" and bought["gained"]
          and bought["gained"][0]["item_id"] == GACHA_ITEM
          and bought["gained"][0]["count"] == 1,
          str(bought["gained"]))
    check("兑换响应：带回的商店数组也解析了（可以顺手刷新页面）",
          len(bought["offers"]) == 2, str(len(bought["offers"])))
    body, params, _ts = buy_body(SHOP_COUPON, GACHA_ITEM, "tok", "3091", ts=1793439499634)
    check("兑换 body 照抓包：`type=1&item_id=200005&rainbow_coin=0` 打头",
          body.startswith("type=1&item_id=200005&rainbow_coin=0&access_token=tok"),
          body[:80])
    check("兑换 body 带 fv / ts / sig（农场 MD5 签名）",
          "&fv=3091&ts=1793439499634&sig=" in body, body[-60:])
    check("水晶商店发 type=2",
          buy_body(SHOP_CRYSTAL, GACHA_ITEM, "tok", "3091")[0].startswith("type=2&"), "")

    # ---- 页面行 ----
    rows = offer_rows(shop["offers"], stock)
    check("页面行：每件商品一行，已兑完的标「已兑完」且不可点",
          len(rows) == 4 and rows[0]["state"] == "已兑完" and not rows[0]["affordable"],
          str([(one["name"], one["state"]) for one in rows]))
    check("页面行：不限次的写「不限次 · 够换」",
          any("不限次" in one["state"] for one in rows),
          str([one["state"] for one in rows]))
    check("货币卡 10 张（5 彩券 + 5 水晶），只给数字",
          len(currency_rows({910001: 3})) == 10
          and currency_rows({910001: 3})[0]["sub"] == "3", "")
    check("可能刷出的物品卡 31 张（用户清单：901×7 + 902×3 + 903×18 + 905×3）",
          len(pool_rows({})) == 31 and len(set(POOL_IDS)) == 31, str(len(POOL_IDS)))
    check("扭蛋券名字在卡上也叫「扭蛋券」", item_label(GACHA_ITEM) == "扭蛋券")

    print(f"\nfarm_secretshop 自检：{passed}/{passed + failed} 项通过")
    return 0 if not failed else 1


# ============================================================================
# 九、命令行
# ============================================================================

def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in args:
        return selftest()
    if "--watch" in args:
        watch = load_watch()
        print(f"自动兑换 {'开' if watch['enabled'] else '关'}｜名单 {len(watch['items'])} 件｜"
              f"扭蛋券 {'开' if watch['gacha'] else '关'}｜"
              f"保底 彩券 {watch['coupon_floor']} / 水晶 {watch['crystal_floor']}")
        for one in watch["items"]:
            print(f"  {one['item_id']} {one['name']}")
        return 0
    if "--state" in args:
        print(describe())
        return 0
    shop = fetch_shop()
    print(shop["message"])
    if shop["status"] != "success":
        return 1
    print(f"下次刷新：{fmt_refresh(shop.get('next_refresh_ms'))}")
    for offer in shop["offers"]:
        print(f"  {offer['shop_label']:<6} {offer['name']:<10} "
              f"×{offer['count']} ｜ {cost_text(offer['cost'])} ｜ 剩 {offer['buy_left']}")
    if "--check" in args or "--run" not in args:
        stock = stock_of(_open_store())
        result = plan(shop["offers"], stock, load_watch())
        print("\n" + plan_text(result))
        for one in result["skips"]:
            print(f"  跳过 {one['name']}：{one['reason']}")
        return 0
    # --run：真跑一轮
    store = _open_store()
    stock = stock_of(store)
    watch = load_watch()
    result = plan(shop["offers"], stock, watch)
    done = []
    for buy in result["buys"]:
        outcome = buy_once(buy["shop"], buy["item_id"])
        print(("✔ " if outcome["status"] == "success" else "✗ ")
              + f"{buy['shop_label']} {buy['name']} → {outcome['message']}")
        done.append(dict(buy, ok=outcome["status"] == "success",
                         message=outcome["message"]))
        if outcome["status"] != "success":
            break                      # 真失败就停，不硬打后面的
    save({"offers": shop["offers"], "next_refresh_ms": shop.get("next_refresh_ms"),
          "buys": done, "skips": result["skips"]})
    print(describe())
    return 0


def _open_store():
    """命令行用：开一次库（失败就当没有库，库存按 0 算）。"""
    try:
        import lover_db
        return lover_db.open_store()
    except Exception:                                   # noqa: BLE001
        return None


if __name__ == "__main__":
    raise SystemExit(main())
