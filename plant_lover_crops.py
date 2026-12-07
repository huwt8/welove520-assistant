#!/usr/bin/env python3
"""恋人空间 —— 农田种植（`POST /v1/game/farm/crops/plant`）+ 数据库回写。

⚠ **这是写操作**（会真的把种子种下去、真的扣金币）。纪律与 `harvest_lover_crops.py` 一致：

* **默认 dry-run**：不加 `--send` 只打印将要发出的请求（含新 ts 与实时算出的 sig）。
* **数据全部来自数据库**：哪些地空着、玩家多少级/多少金币，都读 `lover_db` 的当前快照；
  作物配置（种子价 `plant_cost`、生长秒数 `time_produce`）读 `catalog`。
* **一次一条、只种一种作物**：服务端一条请求只吃**一个 `item_id`** + 一个 `farmlands` 数组
  （设备端 bundle `APIProduce` 就是 `farmlands = fields.map(f => ({id, last_interval:1, x, y}))`），
  所以「多块地同一种作物」合成一条请求。
  **抓包 #21685 实证**：一条请求 `farmlands` 数组带 12 块小麦（另一条 5 块），
  两条的 sig 都被 `lover_sig.calculate_sig` 逐位复现 —— 批量形态与设备端完全同构。
* **ts 逐条新取、sig 逐条重算**：绝不复用旧 ts / 旧签名（复用就是 2026-10-15 那次「账号异常」的成因）。
* **发送前三重校验**：
  1. 本地自洽（从最终 body 反推参数重算签名，必须与 body 内 sig 一致）；
  2. 前置校验（地块在**当前快照**里确实是空地、坐标齐全、作物已解锁、金币够花）；
  3. 复核签名（用样本回放保证算法没被改坏，见自检）。
* **不重试**：任一请求失败（非 200 或 result!=1）立即停止，且**不碰数据库**。
* **条数上限**：每条请求最多 12 块地（`DEFAULT_BATCH_FIELDS`，设备端实证 #21685：
  17 块空地就是拆成 12+5 两条请求发的）；单次默认总共最多 36 块 / 3 条请求
  （`--max-fields`、`--max-batches`），逐条间隔默认 2s（`--delay`），原始报文落盘
  `data/responses/crops-plant-<ts>-<item_id>.req.txt` / `.resp.txt`。

请求形态（device bundle `catch/farm-js/main-index.js:37632` 的 `APIProduce`）
--------------------------------------------------------------------------------
    POST /v1/game/farm/crops/plant
    item_id=201004&farmlands=[{"id":9459974763,"last_interval":1,"x":23,"y":21}]
    &gold_coin=1&access_token=…&fv=3091&ts=1792142484366&sig=79481cc09e348161717a493fbd7372f4

* `farmlands` 是 **JSON 数组**（键顺序 `id, last_interval, x, y`，服务端按此解析，签名也吃这个字符串）；
* `last_interval` **恒为 1**（彩虹币加速路径 `APIProduceByRC` 才用 0）；
* `gold_coin=1` 是**标志位**（恒为 1，不是金额；别和作物配置表的 `gold_coin`（售价）、
  基础段的 `gold_coin`（玩家金币数）混了）；
* **游戏端不做 urlencode**（`lover_api.build_signed_body` 第 57 行同样处理），所以 body 里
  JSON 的双引号是**裸的**，与抓包逐字符一致。

响应语义（与客户端 bundle 的消息常量表对齐）
------------------------------------------
    msg_type 5   FIELD_PLANT   {"item_id":201004,
                                "farmlands":[{"id","x","y","left_time":1800000,"plant_source":1}]}
    msg_type 103 BASIC_INFO    {"gold_cost":2}      ← 实际扣掉的金币

* `left_time` = 距成熟的**剩余毫秒**（= 配置表 `time_produce` × 1000；甘蔗 1800s → 1800000ms）；
* `plant_source` = 1 普通种植 / 0 特殊来源（客户端收获时 `quantity` 由 1 变 2，即产量翻倍）；
* `gold_cost` = `plant_cost × 地块数`（甘蔗 plant_cost=2，抓包实收 gold_cost=2，**两者对上**）；
  客户端处理就是 `changeGoldCoin(-gold_cost)`（bundle:104203）；
* ⚠ **批量种植的响应可以没有 msg_type 103 段**（#21685 两条：12 块与 5 块，响应都只有
  msg_type 5 一段）—— 这时花费按配置表 `plant_cost × 块数` 记账（`apply_plant_response`
  已兜底并出 note），不是异常。

数据库回写（`--send` 成功后自动执行；也可用 `--apply-response 报文` 离线补账）
-------------------------------------------------------------------------
* **地块 → 已种植**：`plant_item_id=item_id`、`plant_time`、`left_time`、`plant_source`
  —— 注意 `left_time` 这里是**加键**（空地本来没有这个键），与收获时的**删键**正好相反；
* `plant_time` 按**客户端同一算式**反推（bundle `onPlant`）：
  `plant_time = op_time + time_produce×1000 − left_time`，本例刚种下 → 正好等于 `op_time`；
* **金币**：`gold_cost` 从基础段 `gold_coin` 标量里扣（`scalar_owner()` 定位段号）；
* **流水 + 变更**：每块地写一条 `plant_log`（`--plant-log` 可查），每个改动一条 `mutation`；
* ⚠ 刻意**不动 `op_time`**：同一快照里其它地块的 `left_time` 是相对**原报文时刻**算的，
  改了 op_time 会让所有地块的成熟判定一起漂移；
* 同一份响应默认**只补一次账**（`plant_log.source` 做幂等键）；确实要重复应用得加 `--force`。

用法
----
    python plant_lover_crops.py --list                        # 只读：空地清单 + 建议作物
    python plant_lover_crops.py --item-id 201004              # dry-run：看将要发的请求
    python plant_lover_crops.py --item-id 201004 --all-empty --send
    python plant_lover_crops.py --item-id 201004 --field-id 9362689325 --send
    python plant_lover_crops.py --item-id last --all-empty --send   # 照上次种的再来一遍
    python plant_lover_crops.py --refresh --item-id 201001 --all-empty --send
    python plant_lover_crops.py --apply-response 报文.txt       # 离线补账（crash 后重放）
    python plant_lover_crops.py --selftest                     # 离线自检（临时库 + 假响应，不发包）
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

ENDPOINT = "crops/plant"
ENDPOINT_PATH = "/v1/game/farm/crops/plant"
MSG_FIELD_PLANT = 5            # 客户端 bundle：FIELD_PLANT
MSG_BASIC_INFO = 103           # BASIC_INFO（这次带的是 gold_cost）

FIELD_EMPTY = -1               # 服务端对「空地」的表达（plant_item_id / plant_time）
GOLD_FLAG = 1                  # 请求参数 gold_coin 恒为 1（bundle APIProduce 的常量，不是金额）
LAST_INTERVAL = 1              # farmlands[].last_interval 恒为 1（彩虹币路径才是 0）
DEFAULT_BATCH_FIELDS = 12      # **每条请求**最多几块地（设备端实证 #21685：17 块空地拆 12+5 两条请求）
DEFAULT_MAX_FIELDS = 36        # **单次总共**最多种几块地（默认 3 条请求 × 12 块）
DEFAULT_MAX_BATCHES = 3        # 单次最多发几条请求（与收获脚本同口径）
DEFAULT_DELAY = 2.0
DEFAULT_TIMEOUT = 20.0
SOURCE_PREFIX = "crops-plant"


# ============================================================================
# 一、作物配置（种子价 / 生长时长 / 解锁等级）
# ============================================================================

def crop_config(item_id: object) -> dict:
    """作物配置表关键项 → `{"name","quantity","exp","plant_cost","time_produce","level_unlock"}`。

    * `plant_cost` = 种**一块地**花的金币（甘蔗 2 / 玉米 1 / 小麦 0）；
      抓包实测种 1 块甘蔗 → 响应 `gold_cost=2`，与它吻合。
    * `time_produce` = 生长**秒数**（甘蔗 1800 = 30 分）；服务端种下后回的
      `left_time` 就是它 × 1000（实测 1800000），两处也对得上。
    """
    cat = catalog.get_catalog()
    info = {"name": cat.name(item_id) or "", "quantity": 1, "exp": 0, "plant_cost": None,
            "time_produce": None, "level_unlock": None, "rainbow_coin": None}
    entry = cat.entry(item_id)
    raw = (entry or {}).get("raw_config") or {}
    for key in ("quantity", "exp", "plant_cost", "time_produce", "level_unlock", "rainbow_coin"):
        if raw.get(key) is not None:
            info[key] = raw[key]
    if info["quantity"] in (None, 0):
        info["quantity"] = 1
    return info


def field_label(item_id: object) -> str:
    """`201004 甘蔗` / `201004 ⚠配置表无此ID`。"""
    return catalog.get_catalog().label(item_id)


def num(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def grow_ms(item_id: object) -> int | None:
    """生长总时长（毫秒）；配置表没有就是 None。"""
    seconds = num(crop_config(item_id).get("time_produce"))
    return seconds * 1000 if seconds is not None else None


def human_ms(value: object) -> str:
    """毫秒 → `30 分` / `2 小时 5 分` / `45 秒`。"""
    ms = num(value)
    if ms is None:
        return "—"
    seconds = int(ms / 1000)
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分" + (f"{seconds % 60} 秒" if seconds % 60 else "")
    return f"{seconds // 3600} 小时" + (f"{seconds % 3600 // 60} 分" if seconds % 3600 // 60 else "")


# ============================================================================
# 二、从数据库数据挑「要种的地」
# ============================================================================

def is_empty(row: dict) -> bool:
    """这块地是不是空地（`plant_item_id <= 0` / 缺失都算空）。"""
    crop = num(row.get("plant_item_id"))
    return crop is None or crop <= 0


def wallet_of(store) -> int | None:
    """玩家当前金币数（基础段 `gold_coin` 标量）；读不到就 None。"""
    if store is None:
        return None
    owner = store.scalar_owner("gold_coin")
    return num(owner[1]) if owner else None


def level_of(store) -> int | None:
    """玩家当前等级（基础段 `level` 标量）；读不到就 None。"""
    if store is None:
        return None
    owner = store.scalar_owner("level")
    return num(owner[1]) if owner else None


def last_planted_item(store) -> int | None:
    """`--item-id last`：从 `plant_log` 里取最近一次种的作物（体现「按库里的记录调」）。"""
    if store is None:
        return None
    rows = store.plant_log(limit=1)
    return num(rows[0].get("item_id")) if rows else None


def suggest_crops(level: int | None, wallet: int | None, limit: int = 8) -> list[dict]:
    """按「等级已解锁 + 生长最快」给可种作物清单（只读配置表，不发包）。

    排序用生长时长升序 —— 农场游戏里单位时间收益最高的一般是最短的作物，
    但这只是**建议**，脚本从不替你选。
    """
    cat = catalog.get_catalog()
    out: list[dict] = []
    for item_id, entry in cat.products.items():
        raw = entry.get("raw_config") or {}
        if num(raw.get("time_produce")) is None or num(raw.get("plant_cost")) is None:
            continue                       # 不是「可种作物」（没有生长时长/种子价）
        unlock = num(raw.get("level_unlock"))
        if level is not None and unlock is not None and unlock > level:
            continue
        cost = num(raw.get("plant_cost")) or 0
        out.append({"item_id": item_id, "name": cat.name(item_id) or str(item_id),
                    "plant_cost": cost, "time_produce": num(raw.get("time_produce")),
                    "exp": num(raw.get("exp")) or 0, "level_unlock": unlock,
                    "affordable": wallet is None or wallet >= cost})
    out.sort(key=lambda x: (x["time_produce"] or 0, x["item_id"]))
    return out[:limit] if limit else out


def pick_fields(rows: list[dict], *, field_ids: tuple[str, ...] = (), all_empty: bool = False,
                max_fields: int = DEFAULT_MAX_FIELDS) -> tuple[list[dict], list[str]]:
    """挑出「要种的地」→ `(地块行, 被跳过的原因)`。

    * 只认**空地**（`plant_item_id <= 0`）；已种着东西的地一律跳过；
    * 给了 `--field-id` 就只认这几块（不存在的会明确报出来，不静默）；
    * 没给 `--field-id` 时必须显式 `--all-empty`（避免手滑把整片地种满）。
    """
    wanted = {str(x).strip() for x in field_ids if str(x).strip()}
    notes: list[str] = []
    picked: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        key = str(row.get("id"))
        if wanted and key not in wanted:
            continue
        if not wanted and not all_empty:
            continue                       # 没指定地块又没 --all-empty：不擅自挑
        seen.add(key)
        if not is_empty(row):
            notes.append(f"跳过地块 {key}：已经种着作物 {field_label(row.get('plant_item_id'))}"
                         "（要换作物得先收获）")
            continue
        if num(row.get("x")) is None or num(row.get("y")) is None:
            notes.append(f"跳过地块 {key}：快照里没有 x/y 坐标，构造不了 farmlands")
            continue
        picked.append(row)
    for key in sorted(wanted - seen):
        notes.append(f"当前快照里没有地块 {key}（换 --refresh 取最新，或核对 ID）")
    if len(picked) > max_fields:
        notes.append(f"只排进前 {max_fields} 块（--max-fields 上限 {max_fields}），"
                     f"剩余 {len(picked) - max_fields} 块下次再种")
        picked = picked[:max_fields]
    return picked, notes


def precheck(picked: list[dict], rows: list[dict], *, item_id: object, store,
             base_ms: int = 0) -> list[str]:
    """发送前的**前置校验**（全部用**库里的数据**，返回问题清单，空 = 通过）。

    校验什么、为什么：
    1. 地块在当前快照里确实是空地 —— 服务端对已种植的地块会拒（甚至风控）；
    2. 地块坐标齐全 —— `farmlands` 里 x/y 是必填；
    3. 作物在配置表里查得到 `time_produce` / `plant_cost` —— 否则回写算不出 `plant_time`；
    4. 玩家等级 ≥ 作物 `level_unlock` —— 不然服务端会拒（浪费一次发包）；
    5. 金币 ≥ `plant_cost × 块数` —— 不然一定失败，还白扣风控额度。

    校验的是「我们手上的数据」；想更稳就先 `--refresh` 取一份最新快照。
    """
    problems: list[str] = []
    cfg = crop_config(item_id)
    if num(item_id) is None:
        problems.append(f"作物 ID 不是数字：{item_id!r}")
        return problems
    for b in ("plant_cost", "time_produce"):
        if cfg.get(b) is not None:
            continue
        if b == "plant_cost":
            # 苹果 205001 … 芒果 205008、蜂糖 211001：配置表里也登记了生长时长，
            # 但**没有种子价** —— 它们产在果树 / 花丛 / 蜂箱上，不种在地块里
            # （2026-10-31 用户指出「果园产物被当成农田作物」）。
            try:
                import store_policy as _sp

                owner = _sp.tree_owner(item_id)
            except Exception:      # noqa: BLE001 —— 判不出来就退回原来那句
                owner = ""
            if owner:
                problems.append(f"{field_label(item_id)} 是**{owner}**的产物（果园花圃），"
                                "不种在地块上 —— 去「果园花圃」逐棵收获（或一键收全部可收）")
                continue
        problems.append(f"{field_label(item_id)} 的配置表里没有 {b}，"
                        "算不出花费/生长时间 —— 不做这种「看不明白的写操作」")
    index = {str(row.get("id")): row for row in rows}
    planted_now = [str(row.get("id")) for row in picked
                   if not is_empty(index.get(str(row.get("id")), row))]
    if planted_now:
        problems.append(f"这些地块在当前快照里已经不是空地了：{', '.join(planted_now[:6])}"
                        f"{' …' if len(planted_now) > 6 else ''}（可能已被种上/快照过期）")
    missing_xy = [str(row.get("id")) for row in picked
                  if num(row.get("x")) is None or num(row.get("y")) is None]
    if missing_xy:
        problems.append(f"这些地块缺 x/y：{', '.join(missing_xy)}")
    if not picked:
        problems.append("没有挑到任何可种的地块")

    level = level_of(store)
    unlock = num(cfg.get("level_unlock"))
    if level is not None and unlock is not None and unlock > level:
        problems.append(f"玩家 Lv{level} 还没到 {field_label(item_id)} 的解锁等级 Lv{unlock}")

    cost_each = num(cfg.get("plant_cost")) or 0
    total_cost = cost_each * len(picked)
    wallet = wallet_of(store)
    if wallet is not None and wallet < total_cost:
        problems.append(f"金币不够：身上 {wallet}，种 {len(picked)} 块 "
                        f"{field_label(item_id)} 要 {total_cost}"
                        f"（每块 plant_cost={cost_each}）")
    return problems


# ============================================================================
# 三、计划请求（只算不发）
# ============================================================================

def farmlands_payload(rows: list[dict]) -> str:
    """构造请求里的 `farmlands`（**紧凑 JSON 字符串**，键顺序与设备端一致）。

    为什么是字符串而不是 list：`lover_api.build_signed_body` 直接做 `f"{k}={v}"`
    （游戏端不做 urlencode），传 list 会写出 Python 的 repr（单引号+空格），
    既不是服务端要的 JSON，也和签名用的 `JSON.stringify` 输出对不上。
    """
    payload = [{"id": int(row["id"]), "last_interval": LAST_INTERVAL,
                "x": int(row["x"]), "y": int(row["y"])} for row in rows]
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def chunk_plans(item_id: int, rows: list[dict],
                *, per_batch: int = DEFAULT_BATCH_FIELDS) -> list["Plan"]:
    """把要种的地块行按**每条请求最多 `per_batch` 块**切成多个 Plan。

    与设备端同口径：#21685 里客户端把 17 块空地拆成 12+5 两条请求 ——
    说明服务端/客户端约定单条请求 12 块，多了自动分批。我们照做，
    而不是把 N 块硬塞进一条请求赌服务端不挑。
    """
    per_batch = max(1, int(per_batch))
    return [Plan(item_id=item_id, rows=rows[i:i + per_batch])
            for i in range(0, len(rows), per_batch)]


@dataclass
class Plan:
    """一组要种的地块 + 一种作物（就是一条请求的全部内容）。"""

    item_id: int
    rows: list[dict]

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
        return len(self.rows)

    @property
    def expect_gold(self) -> int:
        return int(self.config.get("plant_cost") or 0) * self.count

    @property
    def expect_left_time(self) -> int | None:
        return grow_ms(self.item_id)

    def describe(self) -> str:
        return (f"{field_label(self.item_id)} ｜ {self.count} 块空地"
                f"（每块花 {self.config.get('plant_cost')} 金币，共 {self.expect_gold}；"
                f"生长 {human_ms(self.expect_left_time)}）"
                f" ｜ 地块 {', '.join(str(x) for x in self.ids[:8])}"
                f"{' …' if self.count > 8 else ''}")


@dataclass
class Batch:
    """一条将要发出的种植请求（dry-run 也照算，含新 ts 与签名）。"""

    plan: Plan
    params: dict
    body: str
    ts: int
    signing_payload: str
    request_text: str          # access_token 已打码，只用于屏幕展示

    @property
    def stem(self) -> str:
        return f"crops-plant-{self.ts}-{self.plan.item_id}"


def plan_batch(plan: Plan, token: str | None = None, fv: str | None = None) -> Batch:
    """**不发包**，把「将要发出的那一条请求」算清楚（每条新 ts、新签名）。"""
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    params = {"item_id": plan.item_id,
              "farmlands": farmlands_payload(plan.rows),
              "gold_coin": GOLD_FLAG}
    body, body_params, ts = build_signed_body(ENDPOINT, params, real_token, used_fv)
    request_text = build_request_text(ENDPOINT, body)
    return Batch(plan=plan, params=params, body=body, ts=ts,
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
    journal.record(kind="plant", action=f"{field_label(batch.plan.item_id)} {batch.plan.count} 块",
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
    item_id: int | None = None
    op_time: int | None = None
    farm_id: str = ""
    fields: list[dict] = field(default_factory=list)      # 每块地：id/left_time/plant_time
    corrected: list[dict] = field(default_factory=list)   # failFarmlands 校准的地块
    gold_cost: int = 0
    wallet_before: int | None = None
    wallet_after: int | None = None
    mutations: list[int] = field(default_factory=list)
    log_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out: list[str] = []
        for entry in self.fields:
            out.append(f"  地块 {entry['id']} → 已种上 {entry.get('name') or self.item_id}"
                       f"（left_time={entry['left_time']} ≈ {human_ms(entry['left_time'])}，"
                       f"plant_time={entry['plant_time']}）")
        for entry in self.corrected:
            out.append(f"  地块 {entry['id']} 里有 {entry.get('name') or entry['item_id']}"
                       f"（服务端 failFarmlands 说的，left_time={entry['left_time']} ≈ "
                       f"{human_ms(entry['left_time'])}）→ 本地按实况校准，本轮不再往这块地种")
        if self.gold_cost:
            wallet = (f"（金币 {self.wallet_before} → {self.wallet_after}）"
                      if self.wallet_before is not None else "")
            out.append(f"  金币 -{self.gold_cost}{wallet}")
        out += [f"  · {note}" for note in self.notes]
        out += [f"  ✗ {error}" for error in self.errors]
        return out

    def summary(self) -> str:
        fix = f" ｜ 按 failFarmlands 校准 {len(self.corrected)} 块地" if self.corrected else ""
        if not self.ok:
            return "✗ 未回写：" + ("；".join(self.errors) or "（原因未知）") + fix
        if not self.applied:
            if self.corrected:
                return f"只按 failFarmlands 校准了 {len(self.corrected)} 块地（没有新的种植回写）"
            return "（无需回写）"
        return (f"已回写数据库：{len(self.fields)} 块地变已种植 ｜ 金币 -{self.gold_cost} ｜ "
                f"mutation {len(self.mutations)} 条 ｜ 流水 {len(self.log_ids)} 条" + fix)


def parse_plant_response(doc: object) -> tuple[int | None, list[dict], int, int | None, str]:
    """解出种植响应 → `(item_id, farmlands, gold_cost, op_time, farm_id)`。

    `farmlands` 保留服务端给的原字段（id/x/y/left_time/plant_source），
    回写时逐字段用 —— 不自己猜数值。
    """
    item_id: int | None = None
    farmlands: list[dict] = []
    gold_cost = 0
    op_time: int | None = None
    farm_id = ""
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict):
            continue
        op_time = num(message.get("op_time")) or op_time
        farm_id = str(message.get("farm_id") or farm_id)
        if message.get("msg_type") == MSG_FIELD_PLANT:
            item_id = num(message.get("item_id")) or item_id
            for entry in message.get("farmlands") or []:
                if isinstance(entry, dict) and num(entry.get("id")) is not None:
                    farmlands.append(entry)
        if message.get("msg_type") == MSG_BASIC_INFO:
            if num(message.get("gold_cost")) is not None:
                gold_cost += int(num(message.get("gold_cost")))
    return item_id, farmlands, gold_cost, op_time, farm_id


def parse_fail_farmlands(doc: object) -> list[dict]:
    """解出 `failFarmlands` —— 服务端**主动告诉你哪几块地没种上、里面已经有东西**。

    **实测（2026-10-18 真库）**：一条 `result=1` 的种植响应可以同时带两段：

        farmlands     = 6 块（种上了玉米 201002，各 left_time=300000）
        failFarmlands = 3 块（里面已经是小麦 plantItemId=201001，left_time=510087）

    以前只回写 `farmlands`，那 3 块在本地仍是「空地」→ 下一轮补货又拿它们去种 →
    整条请求换回 `20006 农场状态错误`（**一块都种不上，连带着这一轮的补货全废**）。
    而 `farmlands` 只在 `result==1` 时才有，20006 的响应体里连字段都没有
    （`{"result":20006,"error_msg":"农场状态错误"}`）—— 事后再问是问不出来的，
    只能在**拿到响应的这一刻**把这三块地的实况记下来。

    返回 `[{id, plantItemId, left_time, plant_source, x, y}]`（只保留有 id 的条目）。
    """
    out: list[dict] = []
    for message in (doc.get("messages") if isinstance(doc, dict) else None) or []:
        if not isinstance(message, dict) or message.get("msg_type") != MSG_FIELD_PLANT:
            continue
        for entry in message.get("failFarmlands") or []:
            if isinstance(entry, dict) and num(entry.get("id")) is not None:
                out.append(entry)
    return out


def plant_time_from_left(op_time: int | None, left_ms: object, item_id: object) -> int | None:
    """已知「观测时刻的剩余量」反推 `plant_time` —— 用**服务端自己的恒等式**：

        plant_time + 配置生长 == 观测时刻 + left_time
        ⇒ plant_time = op_time + left_time − 配置生长

    这条恒等式就是 `lover_tick.field_anchor_ms` 用的那条，**真库多份快照实测**：
    所有服务端给的地块 `(plant_time + 生长) − (taken_ms + left_time)` 都是同一个
    小偏差（≈ −4.7 秒，来自「响应时刻 vs 快照时刻」），没有例外。

    ⚠ 与 `plant_time_of` 的 bundle 算式 `op_time + 生长 − left_time` **方向相反**。
    两者只在「刚种下（left == 生长）」时数值相同 —— 那正是我们自己发请求的唯一情形，
    所以 bundle 算式在自己种的地上一直是对的。而 `failFarmlands` 给的是**别人种的地**，
    `left` 可能不等于生长（甚至比配置表的生长还长，说明配置表与线上版本对不上），
    这时只有这一条能保证「到期时刻 = op_time + left_time」是对的 —— 到期时刻错了，
    收获通道就会去割一块没熟的地。
    """
    left = num(left_ms)
    total = grow_ms(item_id)
    if op_time is None or left is None or total is None:
        return None
    return int(op_time) + int(left) - int(total)


def reconcile_failed_fields(store, fails: list[dict], *, op_time: int | None,
                            report: ApplyReport | None = None) -> ApplyReport:
    """把 `failFarmlands` 里的实况写回 `farm_field`（**不是**我们种的，所以不记流水/不扣币）。

    写之前先比新旧：本地这条记录如果比这份响应**还新**（`plant_time > op_time`），
    说明它是之后才发生的事（比如刚收获又种了别的），**保留本地**、不倒退。
    本地已经是同一作物、同一剩余时长时静默跳过（`--force` 幂等重放不会刷屏）。
    """
    report = report if report is not None else ApplyReport()
    for entry in fails or []:
        field_id = num(entry.get("id"))
        if field_id is None:
            continue
        occupy = num(entry.get("plantItemId"))
        if occupy is None or int(occupy) < 0:
            report.notes.append(f"地块 {field_id}：服务端说没种上、但没给 plantItemId —— "
                                "不知道里面是什么，先不写（下次取数会校准）")
            continue
        occupy = int(occupy)
        rows = store.table_rows("farm_field", where={"id": field_id})
        if not rows:
            report.notes.append(f"地块 {field_id} 不在当前快照里 —— 跳过校准（下次取数会补上）")
            continue
        row = rows[0]
        left = num(entry.get("left_time"))
        total = grow_ms(occupy)
        if left is None:
            left = total
        plant_time = plant_time_from_left(op_time, left, occupy)
        if plant_time is None:
            report.notes.append(f"地块 {field_id}：既没有 op_time 也没有配置表 time_produce，"
                                "算不出 plant_time —— 跳过校准")
            continue
        if total is not None and int(left) > int(total):
            report.notes.append(
                f"地块 {field_id}：服务端说还剩 {human_ms(left)}，比配置表里"
                f"{field_label(occupy)}的生长 {human_ms(total)} 还长 —— 以服务端为准"
                "（到期时刻 = 观测时刻 + 剩余量），配置表可能要更新")
        local_item = num(row.get("plant_item_id"))
        local_start = num(row.get("plant_time"))
        if local_start is not None and op_time is not None and int(local_start) > int(op_time):
            report.notes.append(
                f"地块 {field_id}：本地记录（{field_label(local_item)}，plant_time={local_start}）"
                "比这份响应新 —— 保留本地，不用 failFarmlands 覆盖")
            continue
        if (local_item is not None and int(local_item) == occupy
                and num(row.get("left_time")) is not None and int(num(row.get("left_time"))) == int(left)):
            continue                                  # 已经是这个状态，幂等重放不必再写
        try:
            mid = store.update_row(
                "farm_field", {"id": field_id},
                {"plant_item_id": occupy, "plant_time": plant_time,
                 "left_time": int(left), "plant_source": num(entry.get("plant_source"))},
                endpoint=ENDPOINT_PATH, status="applied",
                note=f"failFarmlands 校准：这块地里已是 {field_label(occupy)}")
        except SystemExit as exc:
            report.errors.append(f"地块 {field_id} 校准失败：{exc}")
            continue
        report.mutations.append(mid)
        report.corrected.append({"id": field_id, "item_id": occupy,
                                 "name": crop_config(occupy).get("name"),
                                 "left_time": int(left), "plant_time": plant_time})
    return report


def plant_time_of(entry: dict, item_id: object, op_time: int | None) -> int | None:
    """按**客户端同一算式**反推 `plant_time`（bundle `onPlant`）：

        plant_time = op_time + time_produce×1000 − left_time

    刚种下时 left_time 就等于完整生长时长，所以结果正好是 op_time。
    配置表没有 time_produce 时退化为 op_time（至少量级不会错）。
    """
    left = num(entry.get("left_time"))
    if op_time is None:
        return None
    if left is None:
        return int(op_time)
    total = grow_ms(item_id)
    if total is None:
        return int(op_time) if left == 0 else None
    return int(op_time) + total - left


def apply_plant_response(store, doc: object, *, sent_ids: tuple = (), item_id: object = None,
                         source: str = "", note: str = "",
                         force: bool = False) -> ApplyReport:
    """把一份种植响应**回写进数据库**（地块种上 + 扣金币 + 流水）。

    只在服务端确认成功（`result==1`）时回写种上的那批；同一份响应默认只应用一次
    （幂等键 = `crops-plant:<op_time>`），重复补账要显式 `force=True`。

    **例外**：`failFarmlands`（服务端明说「这几块地里已经有东西」）在**任何 result**
    下都会被校准，因为它记的是「本地库哪里错了」，与这次有没有种上无关 ——
    见 `parse_fail_farmlands` 的注释（这是 20006 反复出现的根因）。
    """
    report = ApplyReport()
    if not isinstance(doc, dict):
        report.errors.append("响应不是 JSON 对象")
        return report
    if store is None:
        report.errors.append("没有可用数据库（--no-db），未回写")
        return report

    resp_item, farmlands, gold_cost, op_time, farm_id = parse_plant_response(doc)
    # 0) 先按服务端给的实况校准地块（**在判 result 之前**）：哪怕这条请求整体失败，
    #    把「哪块地里已经有东西」记下来就已经赚了 —— 下一轮不会再去撞同一块地。
    fails = parse_fail_farmlands(doc)
    if fails:
        reconcile_failed_fields(store, fails, op_time=op_time, report=report)

    result = doc.get("result")
    if result != 1:
        report.errors.append(f"服务端没有受理（result={result}），不回写数据库")
        return report

    if resp_item is None:
        resp_item = num(item_id)
    if resp_item is None:
        report.errors.append("响应里没有 item_id（msg_type 5 段缺失），也没有可用的 --item-id，"
                             "不知道该种了什么 —— 拒绝回写")
        return report

    # farmlands 缺失时退回「我们发出去的地块」（响应只给 ids 的服务器版本）
    fallback = False
    if not farmlands and sent_ids:
        implied = grow_ms(resp_item)
        farmlands = [{"id": int(x), "left_time": implied} for x in sent_ids]
        fallback = True

    stamp = op_time or "unknown"
    key = source or f"{SOURCE_PREFIX}:{stamp}"
    if not farmlands:
        report.errors.append("响应里既没有 farmlands，也没给 sent_ids —— 不知道改哪块地，拒绝回写")
        return report

    # 幂等：同一份响应只补一次账（**先判后改**：免得失败时还打印出「已改动」的假象）
    done = [row for row in store.plant_log(limit=200)
            if str(row.get("source") or "").startswith(f"{key}:")]
    if done and not force:
        report.errors.append(
            f"这份响应已经补过账（plant_log 里有 {len(done)} 条同源记录，幂等键 {key}）；"
            "确认要再应用一次就加 --force")
        return report

    report.item_id = resp_item
    report.op_time = op_time
    report.farm_id = farm_id
    cfg = crop_config(resp_item)
    if fallback:
        report.notes.append("响应里没有 msg_type 5 的 farmlands，按**我们发出去的地块**与配置表记账")
    if op_time is None:
        report.notes.append("响应里没有 op_time，plant_time 只能按 left_time 反推（精度略差）")

    # 1) 逐块地：先确认它现在是空地（不是空地就不动，记 note）
    pending: list[dict] = []
    for entry in farmlands:
        field_id = num(entry.get("id"))
        rows = store.table_rows("farm_field", where={"id": field_id})
        if not rows:
            report.notes.append(f"当前快照里没有地块 {field_id}，跳过（下次取数会自然校准）")
            continue
        row = rows[0]
        if not is_empty(row):
            report.notes.append(f"地块 {field_id} 在当前快照里已经种着 "
                                f"{field_label(row.get('plant_item_id'))}，跳过"
                                "（可能已种过，或这份响应与本代快照对不上）")
            continue
        left = num(entry.get("left_time"))
        if left is None:
            left = grow_ms(resp_item)
            report.notes.append(f"地块 {field_id}：响应没给 left_time，按配置表的生长时长记账")
        plant_time = plant_time_of({**entry, "left_time": left}, resp_item, op_time)
        if plant_time is None:
            report.notes.append(f"地块 {field_id}：既没有 op_time 也没有配置表 time_produce，"
                                "算不出 plant_time —— 跳过这块（下次取数会自然校准）")
            continue
        pending.append({"id": field_id, "left_time": left, "plant_time": plant_time,
                        "plant_source": num(entry.get("plant_source")),
                        "x": num(entry.get("x")), "y": num(entry.get("y"))})
    if not pending:
        # 全部地块都已经是目标状态 = 幂等重放（--force 或崩溃后重放），**不是错误**
        if any("已经种着" in note for note in report.notes):
            report.notes.append("所有地块都已经是目标状态（幂等重放），无需改动")
            report.ok = True
            return report
        report.errors.append("没有一块地能在当前快照里定位为空地，未做任何回写")
        return report

    # 2) 花费用**响应给的** gold_cost（权威）；响应没给才按配置表推算
    if gold_cost:
        cost = int(gold_cost)
    else:
        cost = int(cfg.get("plant_cost") or 0) * len(pending)
        report.notes.append(f"响应里没有 gold_cost（批量种植常不带 msg_type 103，#21685 实证），"
                            f"按配置表 plant_cost×块数 推算 = {cost}")
    expected_cost = int(cfg.get("plant_cost") or 0) * len(pending)
    if gold_cost and expected_cost and cost != expected_cost:
        report.notes.append(f"⚠ 花费对不上：响应 -{cost} vs 配置表推算 -{expected_cost}"
                            "（以**响应**为准记账）")

    # 3) 地块 → 已种植（left_time 在这里是**加键**，空地本来没有这个键）
    for entry in pending:
        try:
            mid = store.update_row(
                "farm_field", {"id": entry["id"]},
                {"plant_item_id": resp_item, "plant_time": entry["plant_time"],
                 "left_time": entry["left_time"], "plant_source": entry["plant_source"]},
                endpoint=ENDPOINT_PATH, status="applied",
                note=(f"种植 {cfg['name'] or resp_item}"
                      + (f"（{note}）" if note else "")))
            report.mutations.append(mid)
        except SystemExit as exc:
            report.errors.append(f"地块 {entry['id']} 回写失败：{exc}")
            continue
        report.fields.append({"id": entry["id"], "name": cfg["name"],
                              "left_time": entry["left_time"],
                              "plant_time": entry["plant_time"]})

    # 4) 金币：从基础段的 gold_coin 标量里扣
    if cost:
        owner = store.scalar_owner("gold_coin")
        if owner is None:
            report.notes.append("快照里没有 gold_coin 标量，金币没有写回")
        else:
            seg, value = owner
            report.wallet_before = num(value)
            target = int(num(value) or 0) - cost
            mid = store.set_scalar(seg, "gold_coin", target, endpoint=ENDPOINT_PATH,
                                   status="applied", note=f"种植扣币 -{cost}")
            report.mutations.append(mid)
            report.wallet_after = target
    report.gold_cost = cost

    # 5) 种植流水（幂等键保证「同一份响应只补一次账」）
    for entry in pending:
        log_id, _ = store.log_plant(
            field_id=entry["id"], item_id=resp_item, item_name=cfg["name"],
            x=entry["x"], y=entry["y"], left_time=entry["left_time"],
            plant_source=entry["plant_source"], gold_cost=cfg.get("plant_cost"),
            farm_id=farm_id, op_time=op_time, endpoint=ENDPOINT_PATH,
            source=f"{key}:{resp_item}:{entry['id']}",
            note=note or f"plant_time={entry['plant_time']}")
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
            raise SystemExit(f"✗ 刷新最新数据失败（{result.error}）—— 已中止，没发种植请求")
        doc = result.doc
        if isinstance(doc, dict) and doc.get("result") not in (None, 1):
            raise SystemExit(f"✗ 刷新拿到的 result={doc.get('result')}（多半是 token 过期），"
                             "已中止，没发种植请求")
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


def print_overview(rows: list[dict], origin: str, base_ms: int, store) -> None:
    """只读概览：这块地空了没有、账上有多少钱、能种什么。"""
    stamp = (f" ｜ 报文时刻 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(base_ms / 1000))}"
             if base_ms else "")
    print(f"数据来源：{origin}{stamp}")
    empty = [row for row in rows if is_empty(row)]
    print(f"快照里共 {len(rows)} 块地 ｜ **空地 {len(empty)} 块** ｜ "
          f"已种植 {len(rows) - len(empty)} 块")
    wallet = wallet_of(store)
    level = level_of(store)
    if wallet is not None or level is not None:
        print(f"账号：Lv{level if level is not None else '?'} ｜ "
              f"金币 {wallet if wallet is not None else '?'}")
    if empty:
        print("\n空地坐标：")
        for row in empty[:40]:
            print(f"  · {row.get('id')}  ({row.get('x')},{row.get('y')})")
        if len(empty) > 40:
            print(f"  … 另有 {len(empty) - 40} 块")


def print_suggestions(store, limit: int = 10) -> None:
    """列出「按等级已解锁的可种作物」（含种子价/生长时长），帮人挑 `--item-id`。"""
    level = level_of(store)
    wallet = wallet_of(store)
    crops = suggest_crops(level, wallet, limit=limit)
    if not crops:
        print("\n（配置表里没找到可种作物）")
        return
    print(f"\n按当前等级（Lv{level if level is not None else '?'}）可种的作物"
          f"（按生长时长排序，只是建议）：")
    for entry in crops:
        flag = "" if entry["affordable"] else "  ← 金币不够"
        print(f"  · {entry['item_id']} {entry['name']:<6} 种子 {entry['plant_cost']:>3} 金币 ｜ "
              f"生长 {human_ms((entry['time_produce'] or 0) * 1000):<8} ｜ "
              f"经验 {entry['exp']} ｜ 解锁 Lv{entry['level_unlock']}{flag}")
    hint = store and store.plant_log(limit=1)
    if hint:
        last = hint[0]
        print(f"\n上次种的：{last['item_id']} {last['item_name'] or ''}"
              f"（{last['logged_at']}，地块 {last['field_id']}）"
              f" —— 想照上次再来一遍：--item-id last")


# ============================================================================
# 六、离线自检（临时库 + 假响应，不发包）
# ============================================================================

def selftest() -> int:
    """离线自检：构造「几块空地 + 一条种植响应」，验证选地/签名/解码/回写。

    **不发包**：`plan_batch()` 只算签名与原文；回写走的是真脚本里的同一个
    `apply_plant_response()`，所以覆盖的是真路径。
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

    tmp = Path(tempfile.mkdtemp(prefix="lover_plant_selftest_"))
    try:
        store = lover_db.Store(tmp / "plant.sqlite3")
        # 造三块空地 + 一块已种着的地（源报文不一定有空地，也不一定有已种植的地）
        patch = json.loads(json.dumps(doc))
        fields_msg = next((m for m in patch.get("messages") or []
                           if isinstance(m.get("fields"), list)), None)
        check("自检源报文里有 fields 段", fields_msg is not None)
        sample = list(fields_msg["fields"])
        base_row = next((r for r in sample if r.get("x") is not None), None)
        check("自检源报文里有带坐标的地块", base_row is not None)
        empties = []
        for index in range(3):
            row = dict(base_row or {})
            row.update({"id": 9000000000 + index, "x": 10 + index, "y": 20,
                        "plant_item_id": -1, "plant_time": -1})
            row.pop("left_time", None)
            empties.append(row)
        occupied = dict(base_row or {})
        occupied.update({"id": 9000000099, "x": 30, "y": 30, "plant_item_id": 201001,
                         "plant_time": 1792137721636, "left_time": 60000})
        fields_msg["fields"] = [*empties, occupied, *sample]
        store.save_snapshot(patch, meta, source="selftest", kind="selftest")
        snap = store.current_snapshot()
        base_ms = int(snap.get("taken_ms") or 0)
        rows = store.table_rows("farm_field")

        # --- 选空地 ---
        picked, notes = pick_fields(rows, all_empty=True, max_fields=99)
        picked_ids = {int(r["id"]) for r in picked}
        check("能挑出构造的三块空地", {int(r["id"]) for r in empties} <= picked_ids,
              str(sorted(picked_ids)))
        check("已种着作物的地不会被选中", int(occupied["id"]) not in picked_ids)
        check("空地的 plant_item_id 判定为「空」",
              is_empty({"plant_item_id": -1}) and is_empty({"plant_item_id": 0})
              and is_empty({}) and not is_empty({"plant_item_id": 201004}))
        check("不给 --all-empty 就不擅自挑地", pick_fields(rows)[0] == [])
        only, only_notes = pick_fields(rows, field_ids=(str(empties[0]["id"]),))
        check("--field-id 只挑指定的那块", [int(r["id"]) for r in only] == [int(empties[0]["id"])],
              str(only_notes))
        capped, cap_notes = pick_fields(rows, all_empty=True, max_fields=1)
        check("--max-fields 截断并说明原因", len(capped) == 1 and cap_notes, str(cap_notes[:1]))
        nosee, no_notes = pick_fields(rows, field_ids=("123456789",))
        check("指定了不存在的地块会明确报出来", not nosee and any("没有地块" in n for n in no_notes),
              str(no_notes))

        # --- 前置校验（用库里的等级/金币说话）---
        target_ids = [int(r["id"]) for r in empties]
        picked = [r for r in rows if int(r["id"]) in set(target_ids)]
        wallet_owner = store.scalar_owner("gold_coin")
        if wallet_owner:
            seg, value = wallet_owner
            store.set_scalar(seg, "gold_coin", 1000, endpoint="selftest", status="applied")
        level_owner = store.scalar_owner("level")
        if level_owner:
            store.set_scalar(level_owner[0], "level", 20, endpoint="selftest", status="applied")
        check("前置校验通过（空地 + 金币够 + 等级够）",
              not precheck(picked, rows, item_id=201004, store=store, base_ms=base_ms),
              str(precheck(picked, rows, item_id=201004, store=store, base_ms=base_ms)))
        rich_store = store
        if wallet_owner:
            store.set_scalar(wallet_owner[0], "gold_coin", 1, endpoint="selftest",
                             status="applied")
            check("前置校验能拦住「金币不够」",
                  any("金币不够" in p for p in
                      precheck(picked, rows, item_id=201004, store=store, base_ms=base_ms)))
            store.set_scalar(wallet_owner[0], "gold_coin", 1000, endpoint="selftest",
                             status="applied")
        if level_owner:
            store.set_scalar(level_owner[0], "level", 1, endpoint="selftest", status="applied")
            check("前置校验能拦住「等级不够」（甘蔗要 Lv7）",
                  any("解锁等级" in p for p in
                      precheck(picked, rows, item_id=201004, store=store, base_ms=base_ms)))
            store.set_scalar(level_owner[0], "level", 20, endpoint="selftest", status="applied")
        busy_rows = [dict(r, plant_item_id=201004) if int(r["id"]) == target_ids[0] else r
                     for r in rows]
        check("前置校验能拦住「地块已被种上」",
              any("不是空地" in p for p in precheck(picked, busy_rows, item_id=201004,
                                                    store=rich_store, base_ms=base_ms)))
        check("前置校验能拦住「配置表查不到的作物」",
              any("配置表里没有" in p for p in precheck(picked, rows, item_id=913003,
                                                        store=store, base_ms=base_ms)))
        check("--item-id 不是数字时直接拒",
              any("不是数字" in p for p in precheck(picked, rows, item_id="abc", store=store)))
        # 2026-10-31：苹果 205001 这类「果树产物」在配置表里有 time_produce、
        # 但没有 plant_cost（不是地块作物）—— 以前只说「配置表里没有 plant_cost」，
        # 看不出根因；现在必须明确指向果园花圃。
        _tree_problems = precheck(picked, rows, item_id=205001, store=store, base_ms=base_ms)
        check("前置校验拦住果树产物（苹果 205001）：说清「去果园花圃收」，不说「配置表没有」",
              any("果园花圃" in p and "苹果树" in p for p in _tree_problems)
              and not any("配置表里没有" in p for p in _tree_problems),
              str(_tree_problems))

        # --- 计划请求（不发包）---
        plan = Plan(item_id=201004, rows=picked)
        check("计划里的块数与花费按配置表算",
              plan.count == 3 and plan.expect_gold == 6 and plan.expect_left_time == 1800000,
              f"{plan.count}/{plan.expect_gold}/{plan.expect_left_time}")
        lands = json.loads(farmlands_payload(picked))
        check("farmlands 是紧凑 JSON（键顺序 id/last_interval/x/y）",
              list(lands[0]) == ["id", "last_interval", "x", "y"]
              and lands[0]["last_interval"] == 1, json.dumps(lands[0]))
        check("farmlands 里没有空格（与抓包逐字符一致）",
              ", " not in farmlands_payload(picked) and '": ' not in farmlands_payload(picked))

        # --- 分批（与设备端同口径：每条请求最多 12 块，#21685 实证 17 块拆 12+5）---
        seventeen = picked + [dict(picked[0], id=9100000000 + i, x=40 + i) for i in range(14)]
        plans = chunk_plans(201004, seventeen)
        check("17 块地拆成 12+5 两条请求（同设备端 #21685 的分批）",
              len(plans) == 2 and plans[0].count == 12 and plans[1].count == 5,
              f"{[p.count for p in plans]}")
        check("分批不重不漏（拼回去还是那 17 块）",
              [int(r["id"]) for p in plans for r in p.rows] == [int(r["id"]) for r in seventeen])
        check("单块地也能成批", len(chunk_plans(201004, picked[:1])) == 1)

        batch = plan_batch(plan, token="selftest-token", fv="3091")
        check("请求端点正确", batch.request_text.startswith("POST /v1/game/farm/crops/plant HTTP/1.1"),
              batch.request_text.splitlines()[0])
        check("body 带 item_id / farmlands / gold_coin=1",
              "item_id=201004" in batch.body and "farmlands=[{" in batch.body
              and f"gold_coin={GOLD_FLAG}" in batch.body, batch.body[:220])
        check("body 带 access_token/fv/ts/sig",
              all(k in batch.body for k in ("access_token=", "fv=", "ts=", "sig=")), batch.body[:200])
        check("展示用的请求原文里 token 已打码", "selftest-token" not in batch.request_text)
        verify_batch(batch, token="selftest-token", fv="3091")   # 不自洽会 SystemExit
        check("本地自洽校验通过（签名可从 body 反推）", True)
        second = plan_batch(plan, token="selftest-token", fv="3091")
        check("两条请求的 ts 各自新取（不复用）", second.ts >= batch.ts, f"{batch.ts}/{second.ts}")

        # --- 用**用户给的真实样本**回放签名（算法没被改坏的最硬证据）---
        sample_params = {
            "item_id": 201004,
            "farmlands": '[{"id":9459974763,"last_interval":1,"x":23,"y":21}]',
            "gold_coin": 1,
            "access_token": "<ACCESS_TOKEN>",
            "fv": 3091,
            "ts": 1792142484366,
        }
        import lover_sig

        replay = lover_sig.calculate_sig("POST", ENDPOINT_PATH, sample_params)
        check("抓包样本的 sig 能被复算出来（79481cc0…）",
              replay == "79481cc09e348161717a493fbd7372f4", replay)
        check("样本的签名明文与设备端一致",
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, sample_params)
              .endswith(';[{"id":9459974763,"last_interval":1,"x":23,"y":21}]=farmlands;'),
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, sample_params))

        # --- 抓包批量样本（#21685：12 块小麦一条请求种完）的签名回放 ---
        lands12 = ('[{"id":9362689325,"last_interval":1,"x":20,"y":20},'
                   '{"id":9362689326,"last_interval":1,"x":21,"y":20},'
                   '{"id":9362689327,"last_interval":1,"x":20,"y":21},'
                   '{"id":9362689328,"last_interval":1,"x":21,"y":21},'
                   '{"id":9362689329,"last_interval":1,"x":20,"y":22},'
                   '{"id":9362689330,"last_interval":1,"x":21,"y":22},'
                   '{"id":9362689917,"last_interval":1,"x":22,"y":20},'
                   '{"id":9362689918,"last_interval":1,"x":22,"y":21},'
                   '{"id":9362689919,"last_interval":1,"x":22,"y":22},'
                   '{"id":9459974763,"last_interval":1,"x":23,"y":21},'
                   '{"id":9459974764,"last_interval":1,"x":24,"y":21},'
                   '{"id":9459974765,"last_interval":1,"x":25,"y":21}]')
        bulk_params = dict(sample_params, item_id=201001, farmlands=lands12, ts=1792156335583)
        replay_bulk = lover_sig.calculate_sig("POST", ENDPOINT_PATH, bulk_params)
        check("抓包批量样本（12 块一条请求 #21685）的 sig 能被复算出来（e92c01e2…）",
              replay_bulk == "e92c01e2ea9715b336dd1a704aef5cae", replay_bulk)
        check("批量样本的签名明文与设备端一致（farmlands 数组原样进明文）",
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, bulk_params)
              .endswith(f";{lands12}=farmlands;"),
              lover_sig.build_signing_payload("POST", ENDPOINT_PATH, bulk_params)[-120:])

        # --- 响应解码 ---
        response = {"result": 1, "messages": [
            {"item_id": 201004, "op_time": 1792142484415,
             "farmlands": [{"left_time": 1800000, "plant_source": 1, "x": 10, "y": 20,
                            "id": target_ids[0]},
                           {"left_time": 1800000, "plant_source": 1, "x": 11, "y": 20,
                            "id": target_ids[1]}],
             "msg_type": 5, "adAccelerate": 0},
            {"op_time": 1792142484415, "gold_cost": 4, "msg_type": 103,
             "farm_id": "985100000000001"},
        ]}
        item_id, lands, gold_cost, op_time, farm_id = parse_plant_response(response)
        check("解码出 item_id / op_time / gold_cost",
              item_id == 201004 and op_time == 1792142484415 and gold_cost == 4,
              f"{item_id}/{op_time}/{gold_cost}")
        check("解码出 farmlands 两块（含 left_time 与 plant_source）",
              len(lands) == 2 and int(lands[0]["left_time"]) == 1800000
              and int(lands[0]["plant_source"]) == 1, json.dumps(lands, ensure_ascii=False)[:150])
        check("plant_time 按客户端算式反推（刚种下 = op_time）",
              plant_time_of(lands[0], 201004, op_time) == 1792142484415,
              str(plant_time_of(lands[0], 201004, op_time)))
        check("plant_time 算式对「已长了一会儿」的地块也成立",
              plant_time_of({"left_time": 600000}, 201004, op_time) == op_time + 1200000,
              str(plant_time_of({"left_time": 600000}, 201004, op_time)))

        # --- 回写 ---
        wallet_before = wallet_of(store)
        report = apply_plant_response(store, response, sent_ids=tuple(target_ids),
                                      source="selftest-plant:1792142484415",
                                      note="自检回写")
        check("回写报告 ok 且标记已应用", report.ok and report.applied, str(report.errors))
        check("回写报告列出 2 块地", len(report.fields) == 2, str(report.fields))
        check("回写报告记下扣币 4", report.gold_cost == 4, str(report.gold_cost))
        first = store.table_rows("farm_field", where={"id": target_ids[0]})[0]
        check("回写：地块变成已种植（plant_item_id=201004）",
              int(first["plant_item_id"]) == 201004, str(first)[:140])
        check("回写：left_time 落到真列（= 响应里的 1800000）",
              int(first["left_time"]) == 1800000, str(first.get("left_time")))
        check("回写：plant_time 按算式写回", int(first["plant_time"]) == 1792142484415,
              str(first.get("plant_time")))
        check("回写：plant_source 写回 1", int(first.get("plant_source") or -1) == 1,
              str(first.get("plant_source")))
        fresh, _ = store.load_document()
        plain = next((f for m in lover_db.messages_of(fresh) if isinstance(m.get("fields"), list)
                      for f in m["fields"] if int(f.get("id", -1)) == target_ids[0]), None)
        check("回写：归档 JSON 里 left_time 是**加键**（空地本来没有这个键）",
              plain is not None and int(plain.get("left_time", -1)) == 1800000, str(plain))
        check("回写：金币按响应的 gold_cost 扣（1000 → 996）",
              wallet_before == 1000 and wallet_of(store) == 996,
              f"{wallet_before} → {wallet_of(store)}")
        check("回写：地块能被 plant_item_id 索引查到",
              len(store.table_rows("farm_field", where={"plant_item_id": 201004})) >= 2)
        check("回写：流水 2 条", len(report.log_ids) == 2, str(report.log_ids))
        psum = store.plant_summary()
        check("回写：种植流水汇总口径正确（2 条 / 2 块地 / 金币 4）",
              psum["records"] == 2 and int(psum["fields"]) == 2 and int(psum["gold"]) == 4,
              str(psum)[:140])
        check("回写：mutation 记为 applied",
              any(m["id"] in report.mutations and m["status"] == "applied"
                  for m in store.mutations(status="applied", limit=20)))

        # --- 幂等：同一份响应补两次 ---
        again = apply_plant_response(store, response, sent_ids=tuple(target_ids),
                                     source="selftest-plant:1792142484415")
        check("幂等：同一份响应第二次被拦住（不改数据库）",
              not again.ok and not again.applied and any("已经补过账" in e for e in again.errors),
              str(again.errors))
        check("幂等：金币没有被扣第二次", wallet_of(store) == 996, str(wallet_of(store)))
        forced = apply_plant_response(store, response, sent_ids=tuple(target_ids),
                                      source="selftest-plant:1792142484415", force=True)
        check("--force 时幂等重放不报错（只是「无需改动」）",
              forced.ok and not forced.applied
              and any("无需改动" in n for n in forced.notes), str(forced.notes))
        check("--force 时「已经种着作物」的地块被跳过、不重复扣币",
              not forced.fields and not forced.gold_cost
              and any("已经种着" in n for n in forced.notes), str(forced.notes))

        # --- failFarmlands：服务端明说「这几块地里已经有东西」→ 本地必须当场校准 ---
        # 真库实证（2026-10-18）：一条 result=1 的响应同时带 farmlands 6 块（种上玉米）
        # 与 failFarmlands 3 块（里面已是小麦 201001）。以前只回写前者，那 3 块在本地
        # 仍是「空地」→ 下一轮又去种 → 20006「农场状态错误」，整条请求被拒。
        fail_doc = {"result": 1, "messages": [
            {"item_id": 201002, "op_time": 1792297414899,
             "farmlands": [{"left_time": 300000, "plant_source": 1, "x": 20, "y": 20,
                            "id": 9100000002}],
             "failFarmlands": [{"left_time": 510087, "plant_source": 1, "x": 22, "y": 20,
                                "plantItemId": 201001, "id": 9100000001}],
             "msg_type": 5, "adAccelerate": 0},
            {"op_time": 1792297414899, "gold_cost": 1, "msg_type": 103,
             "farm_id": "985100000000001"},
        ]}
        fails = parse_fail_farmlands(fail_doc)
        check("解出 failFarmlands 的地块与 plantItemId",
              len(fails) == 1 and int(fails[0]["id"]) == 9100000001
              and int(fails[0]["plantItemId"]) == 201001,
              json.dumps(fails, ensure_ascii=False)[:120])
        check("没有 failFarmlands 的响应解出空清单（不误伤正常响应）",
              parse_fail_farmlands(response) == [])

        fail_store = lover_db.Store(tmp / "fail.sqlite3")
        fail_patch = json.loads(json.dumps(doc))
        fail_msg = next((m for m in fail_patch.get("messages") or []
                         if isinstance(m.get("fields"), list)), None)
        for other in fail_patch.get("messages") or []:
            if other is not fail_msg and isinstance(other.get("fields"), list):
                other.pop("fields", None)            # 只留这一份字段段，免得别的段又塞地块
        fail_msg["fields"] = [
            {**(base_row or {}), "id": 9100000001, "x": 22, "y": 20,
             "plant_item_id": -1, "plant_time": -1},
            {**(base_row or {}), "id": 9100000002, "x": 20, "y": 20,
             "plant_item_id": -1, "plant_time": -1},
        ]
        for row in fail_msg["fields"]:
            row.pop("left_time", None)               # 空地上本来没有这个键
        fail_store.save_snapshot(fail_patch, meta, source="selftest-fail", kind="selftest")
        before_free = {int(r["id"]) for r in
                       pick_fields(fail_store.table_rows("farm_field"), all_empty=True)[0]}
        check("校准前两块地都是空地（这是「下一轮会再撞 20006」的前提）",
              {9100000001, 9100000002} <= before_free, str(sorted(before_free)))

        fail_report = apply_plant_response(fail_store, fail_doc, sent_ids=(9100000002,),
                                           source="selftest-fail:1792297414899")
        fail_row = fail_store.table_rows("farm_field", where={"id": 9100000001})[0]
        check("failFarmlands 的地块被写回成「已种小麦」（不再当空地）",
              fail_report.ok and fail_report.corrected
              and int(fail_row["plant_item_id"]) == 201001,
              f"{str(fail_report.errors)} / {fail_row}")
        check("校准的 plant_time 按服务端恒等式反推（op + 剩余 − 生长，不是玉米的）",
              int(fail_row["plant_time"]) == 1792297414899 + 510087 - (grow_ms(201001) or 0),
              str(fail_row["plant_time"]))
        check("校准后的到期时刻正好 = 观测时刻 + 服务端给的剩余量（收获通道靠它）",
              int(fail_row["plant_time"]) + (grow_ms(201001) or 0) == 1792297414899 + 510087,
              str(int(fail_row["plant_time"]) + (grow_ms(201001) or 0)))
        check("服务端剩余比配置表的生长还长时**明说**（不静默糊过去）",
              any("还长" in n for n in fail_report.notes), str(fail_report.notes[:3]))
        check("plant_time_from_left 与 lover_tick 的锚点恒等式同一条",
              plant_time_from_left(1792142484415, 60000, 201004) + 1800000
              == 1792142484415 + 60000)
        check("left == 生长时两条算式同值（自己种的地怎么算都一样）",
              plant_time_from_left(1792142484415, 1800000, 201004) == 1792142484415
              and plant_time_of({"left_time": 1800000}, 201004, 1792142484415) == 1792142484415)
        check("校准的 left_time 用响应给的原值（510087），不自己编",
              int(fail_row["left_time"]) == 510087, str(fail_row["left_time"]))
        check("同一条响应里，校准字段与「种上了」的字段互不串（两块地各自正确）",
              int(fail_store.table_rows(
                  "farm_field", where={"id": 9100000002})[0]["plant_item_id"]) == 201002,
              str(fail_store.table_rows("farm_field", where={"id": 9100000002})[0]))
        check("校准后这块地不再进「空地」候选（补货不会再挑它）",
              9100000001 not in {int(r["id"]) for r in
                                 pick_fields(fail_store.table_rows("farm_field"),
                                             all_empty=True)[0]})
        check("校准不记种植流水、不扣金币（不是我们种的）",
              fail_report.gold_cost == 1 and len(fail_report.log_ids) == 1,
              f"gold={fail_report.gold_cost} logs={fail_report.log_ids}")

        replay_fail = apply_plant_response(fail_store, fail_doc, sent_ids=(9100000002,),
                                           source="selftest-fail:1792297414899", force=True)
        check("failFarmlands 校准是幂等的（重放不再写第二遍）",
              replay_fail.ok and not replay_fail.corrected, str(replay_fail.corrected[:2]))

        fail_store.update_row("farm_field", {"id": 9100000001},
                              {"plant_item_id": 201004, "plant_time": 1792297414899 + 5000,
                               "left_time": 1800000},
                              endpoint="selftest", status="applied")
        newer = apply_plant_response(fail_store, fail_doc, sent_ids=(9100000002,),
                                     source="selftest-fail:newer", force=True)
        check("本地记录比响应**新**时不被 failFarmlands 覆盖（不倒退）",
              not newer.corrected and any("保留本地" in n for n in newer.notes),
              str(newer.notes[:2]))
        check("……本地那块仍然是甘蔗 201004",
              int(fail_store.table_rows(
                  "farm_field", where={"id": 9100000001})[0]["plant_item_id"]) == 201004)

        fail_store.update_row("farm_field", {"id": 9100000002},
                              {"plant_item_id": -1, "plant_time": -1},
                              endpoint="selftest", status="applied")
        rejected = {"result": 20006, "error_msg": "农场状态错误", "messages": [
            {"item_id": 201002, "op_time": 1792297415000, "msg_type": 5,
             "failFarmlands": [{"left_time": 400000, "plant_source": 1, "x": 20, "y": 20,
                                "plantItemId": 201001, "id": 9100000002}]}]}
        bad = apply_plant_response(fail_store, rejected, source="selftest-fail:20006")
        check("整条被拒（20006）也照样按 failFarmlands 校准 —— 这是唯一能拿到线索的时刻",
              (not bad.ok) and bad.corrected
              and int(fail_store.table_rows(
                  "farm_field", where={"id": 9100000002})[0]["plant_item_id"]) == 201001,
              f"{bad.errors} / {bad.corrected}")
        check("被拒时错误里仍写明「没有受理」（校准不掩盖失败）",
              any("没有受理" in e for e in bad.errors), str(bad.errors))

        # --- 边界：响应里没有 farmlands（退回 sent_ids）---
        thin = {"result": 1, "messages": [
            {"item_id": 201002, "op_time": 1792142499999, "msg_type": 5},
            {"op_time": 1792142499999, "gold_cost": 1, "msg_type": 103},
        ]}
        thin_report = apply_plant_response(store, thin, sent_ids=(target_ids[2],),
                                           item_id=201002,
                                           source="selftest-plant:thin")
        check("响应缺 farmlands 时按 sent_ids 记账（并说明）",
              thin_report.ok and thin_report.fields
              and any("按**我们发出去的地块**" in n for n in thin_report.notes),
              str(thin_report.notes))
        check("退回路径也用配置表算 left_time（玉米 201002 生长 300 秒）",
              int(store.table_rows("farm_field", where={"id": target_ids[2]})[0]["left_time"])
              == 300000,
              str(store.table_rows("farm_field", where={"id": target_ids[2]})[0].get("left_time")))
        check("配置表里查得到玉米（自检数据的可信度）",
              crop_config(201002).get("time_produce") == 300, str(crop_config(201002)))

        # --- 空值/异常响应 ---
        check("result!=1 时拒绝回写",
              not apply_plant_response(store, {"result": 0, "messages": []}).ok)
        check("非 JSON 对象时拒绝回写", not apply_plant_response(store, "not-a-doc").ok)
        check("--no-db（store=None）时拒绝回写",
              not apply_plant_response(None, response).ok)
        check("没有地块 ID 时拒绝回写",
              not apply_plant_response(store, {"result": 1, "messages": [
                  {"item_id": 201004, "msg_type": 5, "op_time": 1}]}).ok)

        # --- 建议清单与「按库里的记录调」---
        crops = suggest_crops(20, 1000, limit=5)
        check("建议清单只含配置表里真能种的作物", bool(crops) and all(
            c["time_produce"] and c["plant_cost"] is not None for c in crops), str(crops[:2]))
        check("建议清单按生长时长升序", [c["time_produce"] for c in crops] ==
              sorted(c["time_produce"] for c in crops))
        check("等级不够的作物不出现在建议里",
              all(c["level_unlock"] is None or c["level_unlock"] <= 20 for c in crops))
        check("--item-id last 能从 plant_log 取到最近种的作物",
              last_planted_item(store) == 201002, str(last_planted_item(store)))
        blank_store = lover_db.Store(tmp / "empty.sqlite3")
        check("库里没有种植记录时 last 返回 None",
              last_planted_item(blank_store) is None)
        blank_store.close()

        check("plant_log 不挂快照（没有外键，prune 的 CASCADE 删不到它）",
              not store.query('PRAGMA foreign_key_list("plant_log")'))
        check("零依赖：只用标准库", "sqlite3" in sys.modules)
        store.close()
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
        description="农田种植（默认 dry-run；--send 才真发）")
    parser.add_argument("--list", action="store_true",
                        help="只读：列出当前快照里的空地 + 按等级可种的作物后退出")
    parser.add_argument("--item-id", help="种什么作物（道具 ID）；也可写 `last` = 照上次种的")
    parser.add_argument("--field-id", action="append", default=[],
                        help="指定地块 ID（可多次；不给就得配 --all-empty）")
    parser.add_argument("--all-empty", action="store_true", help="把所有空地都种上")
    parser.add_argument("--max-fields", type=int, default=DEFAULT_MAX_FIELDS,
                        help=f"单次总共最多种几块地（默认 {DEFAULT_MAX_FIELDS}）")
    parser.add_argument("--max-batches", type=int, default=DEFAULT_MAX_BATCHES,
                        help=f"单次最多发几条请求（默认 {DEFAULT_MAX_BATCHES}，"
                             f"每条最多 {DEFAULT_BATCH_FIELDS} 块）；超出的下次再种")
    parser.add_argument("--send", action="store_true", help="真的发送（默认只打印）")
    parser.add_argument("--refresh", action="store_true",
                        help="种植前先发一次 panorama 取最新快照并入库（只读请求，不改服务端状态）")
    parser.add_argument("--apply-response", type=Path, metavar="报文",
                        help="离线把一份种植响应回写数据库（不发包；crash 后补账用）")
    parser.add_argument("--force", action="store_true", help="允许把同一份响应重复应用一次")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="发送间隔秒（默认 2）")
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
        report = apply_plant_response(store, apply_doc,
                                      item_id=(None if args.item_id in (None, "last")
                                               else args.item_id),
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

    # ---- 解析作物：`last` → 从库里的种植流水取 ----
    want_item = args.item_id
    if want_item == "last":
        resolved = last_planted_item(store)
        if resolved is None:
            raise SystemExit("✗ --item-id last：库里还没有种植记录（plant_log 是空的），"
                             "请直接给作物 ID，例如 --item-id 201004")
        print(f"--item-id last → 用上次种的 {field_label(resolved)}")
        want_item = str(resolved)

    # ---- 挑地（数据全部来自库里的当前快照）----
    rows, base_ms, origin = current_fields(store, refresh=args.refresh, token=args.token,
                                           fv=args.fv, timeout=args.timeout,
                                           use_proxy=args.use_proxy,
                                           force_refresh=args.force_refresh)
    if args.list or not want_item:
        print_overview(rows, origin, base_ms, store)
        print_suggestions(store)
        if not want_item and not args.list:
            print("\n只列清单。要种就加 --item-id <作物ID>（可写 last 表示照上次种的）"
                  "，配 --all-empty 或 --field-id <地块ID>。")
        store and store.close()
        return 0

    picked, notes = pick_fields(rows, field_ids=tuple(args.field_id),
                                all_empty=args.all_empty, max_fields=args.max_fields)

    plan_all = Plan(item_id=int(want_item), rows=picked)
    plans = chunk_plans(plan_all.item_id, picked)
    if len(plans) > args.max_batches:
        cap = args.max_batches * DEFAULT_BATCH_FIELDS
        skipped = picked[cap:]
        picked = picked[:cap]
        plans = chunk_plans(plan_all.item_id, picked)
        notes.append(f"需要 {len(chunk_plans(plan_all.item_id, plan_all.rows))} 条请求，"
                     f"超过单次上限 {args.max_batches} 条；本次只种前 {cap} 块，"
                     f"剩 {len(skipped)} 块（{', '.join(str(r['id']) for r in skipped[:4])}"
                     f"{' …' if len(skipped) > 4 else ''}）跑一次或调大 --max-batches 再种")
    print(f"数据来源：{origin}")
    if base_ms:
        print(f"报文时刻：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(base_ms / 1000))}")
    print(f"作物：{field_label(want_item)} ｜ 挑到 {len(picked)} 块空地"
          f"{'（--all-empty）' if args.all_empty else ''} ｜ "
          f"{'拆成 %d 条请求' % len(plans) if len(plans) > 1 else '1 条请求'}"
          f"（每条最多 {DEFAULT_BATCH_FIELDS} 块，同设备端 #21685 的 12+5 分批）")
    for note in notes:
        print("  · " + note)
    if not picked:
        print("\n没有可种的地块，退出。")
        store and store.close()
        return 0

    print("计划：" + plan_all.describe())

    # ---- 前置校验（用同一份快照 + 库里的等级/金币，绝不「先发了再校验」）----
    problems = precheck(picked, rows, item_id=plan_all.item_id, store=store, base_ms=base_ms)
    if problems:
        print("\n✗ 前置校验未通过（没有发出任何请求）：")
        for problem in problems:
            print("  - " + problem)
        print("  提示：加 --refresh 先取一份最新快照，或核对地块 ID / 作物 ID。")
        store and store.close()
        return 2
    age_min = (time.time() * 1000 - base_ms) / 60000 if base_ms else 0
    if age_min > 10:
        print(f"⚠ 快照已是 {age_min:.0f} 分钟前的；地块可能已被种上 —— "
              "更稳的做法是加 --refresh 先取最新数据。")

    print(f"\n准备发 {len(plans)} 条种植请求（每条新 ts / 新签名；不重试）："
          f"{len(picked)} 块地，{'真发' if args.send else 'dry-run'}")

    ok_batches = 0
    for index, plan in enumerate(plans, 1):
        batch = plan_batch(plan, token=args.token, fv=args.fv)
        verify_batch(batch, token=args.token, fv=args.fv)
        print(f"\n── 第 {index}/{len(plans)} 条  {field_label(plan.item_id)}"
              f"  {plan.count} 块地  ts={batch.ts}")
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
            store and store.close()
            return 1
        if args.raw:
            print(boxed("原始响应", response_text))
        if args.json:
            print(payload)
        try:
            response_doc = json.loads(payload)
        except json.JSONDecodeError:
            print(f"✗ 第 {index} 条响应不是 JSON（{status}）：{payload[:200]} —— 已停止，未回写数据库")
            store and store.close()
            return 1
        code = response_doc.get("result") if isinstance(response_doc, dict) else None
        if status != 200 or code != 1:
            print(f"✗ 第 {index} 条未被受理（HTTP {status} result={code}）—— "
                  "已停止，不重试、未回写数据库")
            print(f"   请求原文：{req_path}\n   响应原文：{resp_path}")
            store and store.close()
            return 1
        print(f"   ← HTTP {status} ｜ 已落盘 {req_path.name} / {resp_path.name}")

        report = apply_plant_response(store, response_doc, sent_ids=tuple(plan.ids),
                                      item_id=plan.item_id,
                                      source=f"{SOURCE_PREFIX}:{batch.ts}",
                                      note=f"{field_label(plan.item_id)} ×{plan.count} 块")
        for line in report.lines():
            print(line)
        print("   " + report.summary())
        if not report.ok:
            print("   ⚠ 种植已被服务端受理，但数据库回写有报错 —— 上面的 ✗ 逐条看；"
                  "可稍后 --apply-response 用落盘的响应补账。")
            print(f"   落盘响应：{resp_path}")
        else:
            ok_batches += 1
        if index < len(plans) and args.delay:
            time.sleep(args.delay)

    if not args.send:
        print("\n[dry-run] 未发送。确认无误后加 --send。")
    else:
        print(f"\n完成 {ok_batches}/{len(plans)} 条（逐条新 ts / 新签名，无重试）。"
              "看板里点「重新加载」即可看到更新后的地块状态。")
    store and store.close()
    return 0 if (not args.send or ok_batches == len(plans)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
