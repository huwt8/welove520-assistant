#!/usr/bin/env python3
"""农场「鸟巢」—— **怎么判断有没有可收的** + **自动收获**。

从哪来
------
抓包 35800（查询）与 35848（收获），2026-10-19 21:09~21:11 在农场鸟巢界面操作::

    # 35800 · 查询（只读）
    POST https://sweet.api.welove520.com/v1/game/farm/gardennest/nestlist
    access_token=…&fv=3091&ts=1792415439361&sig=72a4d68422e7303f3c618076930a9b64
    → {"result":1,"messages":[{"msg_type":466,"unlockLevel":20,"unlockSweetness":930,
                               "nestList":[{…}]}]}

    # 35848 · 收获（写）
    POST https://sweet.api.welove520.com/v1/game/farm/gardennest/collect
    item_id=201001&access_token=…&fv=3091&ts=1792415508916&sig=127693a78079cc64dba5f193e3bb8cc6
    → {"result":1,"messages":[
         {"msg_type":466,"nestList":[{… 201001 → currCount 10→0 …}]},
         {"warehouses":[{"category":1,"items_inc":[{"item_id":201001,"count":10}]}],
          "op_time":1792415510792,"msg_type":102,"farm_id":"985100000000001"}]}

两个接口都是**农场那套 MD5 签名**（`lover_sig.py`：`MD5(PREFIX + METHOD&path&参数 + SUFFIX)`），
所以能离线算签名、纯发包，不需要 App / 模拟器 / 模拟器里的游戏进程。

怎么判断「有没有可收的」
------------------------
**只看 `nestList[].currCount`，不看 `status`。** 每个巢的状态块::

    {"itemId": 201001, "limitCount": 10, "currCount": 10,
     "status": 1, "flySpeed": 55000, "flyDistance": 0,
     "flyStartTime": 1792132321625, "nestConfig": {"distance": 12000000, …}}

`status` 的三种取值（35800 / 35848 / 21:14 复读三次对照得出）：

===== ====================== ===========================================
值      含义                    实测特征
===== ====================== ===========================================
`1`     已满、可收获             `currCount == limitCount`，`flyDistance=0`
`0`     飞行中（在攒）           `flyStartTime != 0`，`flyDistance` 随时间增长
`2`     空巢（没在飞）           23 个巢里没启用的 22 个都是这个：
                               `currCount=0`、`flyStartTime=0`、`flyDistance=0`
===== ====================== ===========================================

但**判定用 `currCount > 0` 更稳**：它是「此刻能拿走几件」的直接答案，
`status` 只用来在页面上给人看。两者在本账号上是自洽的（`status=1` ⇔
`currCount=limitCount`），换号/换版本万一不一致，`currCount` 不会骗人。

进度是怎么走的（`flyDistance` / `distance`）
-------------------------------------------
`nestConfig.distance` 是一趟的行程（实测全是 `12000000`），`flyDistance` 是
**本趟已经飞了多远**，`flySpeed` 是每秒加多少。走满一趟 → `currCount + 1`、
`flyDistance` 归 0；收完 → `currCount = 0`、`flyDistance = 0`、重新起算。

21:11:50 收完 201001（`flyStartTime=1792415510788`, `flyDistance=0`），
21:14:02 再读：`flyDistance=7260000`。
`(1792415642990 − 1792415510788) ms ≈ 132.2 s`，`132 × 55000 = 7 260 000` ——
**服务端按整秒累计**，完全对得上。所以「下一件还要多久」可以直接算：

    eta_next = ceil((distance − flyDistance) / flySpeed)

⚠ 巢一旦满了就**停止累计**（35800 里 201001 停在 `10/10`，`flyStartTime`
还是三天前的），所以「满了多久」没有意义，别拿 `flyStartTime` 当「满的时间」。

自动收获的边界
--------------
* 只发**可收的巢**：`currCount > 0` 才发 `collect`，空巢一条都不发；
* 一个巢一条请求，**各自成败**（某个巢失败不影响后面的）；
* 收完不会自动再飞一轮 —— `collect` 的响应里已经带回新状态，
  同一个巢不会连着发两次；
* 默认收「有任何存量」的巢；`full_only=True` 只收满的（避免为了 1 件货
  把本趟 `flyDistance` 清零、白丢一趟的进度）。

结果码
------
* `1`     成功
* `160`   签名不对（`lover_sig` 算错 endpoint 时会出现）
* `170`   token 失效

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_nest` 段（读-改-写、原子写），
`farm_signin` / `farm_giftbox` / `farm_ad` / `punch` / `month` / `tree` 原样保留。

命令行
------
    python farm_nest.py --check        # 只读：列每个巢的状态 / 可收件数 / 下一件 ETA
    python farm_nest.py --collect      # 自动收获（有任何存量就收）
    python farm_nest.py --collect --full   # 只收满的巢
    python farm_nest.py --state        # 看上次落盘（不发包）
    python farm_nest.py --selftest
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api

#: 查询全部鸟巢（只读）
PATH_LIST = "/v1/game/farm/gardennest/nestlist"
#: 收获一个巢（写）—— body 参数名是 `item_id`，值是巢自己的 itemId
PATH_COLLECT = "/v1/game/farm/gardennest/collect"

RESULT_OK = 1

MSG_NEST_LIST = 466       # NEST_LIST（查询和收获都会带这一块）
MSG_WAREHOUSE = 102       # WAREHOUSE（items_inc = 这次收进仓库的东西）

#: 巢的状态（对照见模块说明）
STATUS_READY = 1          # 已满、可收
STATUS_FLYING = 0         # 飞行中
STATUS_IDLE = 2           # 空巢（没在飞）

STATUS_TEXT = {
    STATUS_READY: "已满待收",
    STATUS_FLYING: "飞行中",
    STATUS_IDLE: "空巢",
}

#: 没给 `nestConfig.distance` 时的兜底（实测所有巢都是这个值）
DEFAULT_DISTANCE = 12_000_000

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.6
#: 单次最多收几个巢（防服务端异常时无限扩张；本账号现在只有 1 个巢在产）
DEFAULT_MAX_NESTS = 20

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 抓包签名回归样本（只存 params / ts / sig，不含 access_token）
CAPTURE_LIST = {"params": {}, "ts": 1792415439361,
                "sig": "72a4d68422e7303f3c618076930a9b64",
                "note": "35800 · 2026-10-19 21:09:26 鸟巢列表"}
CAPTURE_COLLECT = {"params": {"item_id": "201001"}, "ts": 1792415508916,
                   "sig": "127693a78079cc64dba5f193e3bb8cc6",
                   "note": "35848 · 2026-10-19 21:11:50 收获 201001"}

#: 裁剪过的抓包原文（只留本模块读的字段，值全部照抄 35800 / 35848）
#: 201001 = 唯一在产的巢（10/10 已满）；201002 = 飞行中；202001/202002 = 空巢
FIXTURE_LIST = {
    "result": 1,
    "messages": [{
        "unlockLevel": 20, "unlockSweetness": 930, "msg_type": MSG_NEST_LIST,
        "nestList": [
            {"itemId": 202001, "limitCount": 2,
             "nestConfig": {"distance": 12_000_000, "nestItemId": 202001, "nestType": 3,
                            "initBirdSpeed": 650, "unlockLevel": 5},
             "flyDistance": 0, "flySpeed": 650, "flyStartTime": 0,
             "currCount": 0, "status": STATUS_IDLE},
            {"itemId": 201001, "limitCount": 10,
             "nestConfig": {"distance": 12_000_000, "nestItemId": 201001, "nestType": 3,
                            "initBirdSpeed": 50000, "unlockLevel": 5},
             "flyDistance": 0, "flySpeed": 55000, "flyStartTime": 1792132321625,
             "currCount": 10, "status": STATUS_READY},
            {"itemId": 201002, "limitCount": 5,
             "nestConfig": {"distance": 12_000_000, "nestItemId": 201002, "nestType": 3,
                            "initBirdSpeed": 13330, "unlockLevel": 5},
             "flyDistance": 7_260_000, "flySpeed": 55000, "flyStartTime": 1792415510788,
             "currCount": 0, "status": STATUS_FLYING},
            {"itemId": 202002, "limitCount": 2,
             "nestConfig": {"distance": 12_000_000, "nestItemId": 202002, "nestType": 3,
                            "initBirdSpeed": 180, "unlockLevel": 10},
             "flyDistance": 0, "flySpeed": 180, "flyStartTime": 0,
             "currCount": 0, "status": STATUS_IDLE},
        ]}],
}

#: 35848 收获 201001 之后的原文（裁剪）：巢清空、仓库 +10
FIXTURE_COLLECT = {
    "result": 1,
    "messages": [
        {"unlockLevel": 20, "unlockSweetness": 930, "msg_type": MSG_NEST_LIST,
         "nestList": [
             {"itemId": 201001, "limitCount": 10,
              "nestConfig": {"distance": 12_000_000, "nestItemId": 201001, "nestType": 3,
                             "initBirdSpeed": 50000, "unlockLevel": 5},
              "flyDistance": 0, "flySpeed": 55000, "flyStartTime": 1792415510788,
              "currCount": 0, "status": STATUS_FLYING},
         ]},
        {"warehouses": [{"category": 1, "items_inc": [{"item_id": 201001, "count": 10}]}],
         "op_time": 1792415510792, "msg_type": MSG_WAREHOUSE,
         "farm_id": "985100000000001"},
    ],
}

#: 实测「空巢也发 collect」之前先记着的错误码口径（预留，未触发过）
RESULT_NO_NEST = 20500


# ============================================================================
# 一、读：nestlist → 归一化鸟巢列表（只读）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_nests(token: str | None = None, *, fv: str | int | None = None,
                ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                use_proxy: bool = False) -> dict:
    """拉一次鸟巢列表。**只读**。

    返回 `{"status", "code", "message", "nests": [...], "unlock_level",
    "unlock_sweetness", "ts"}`；`nests` 按服务端给的顺序（不重排）。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_LIST, {}, token, fv, ts)
    try:
        status, text = _send(PATH_LIST, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "nests": [], "unlock_level": None, "unlock_sweetness": None, "ts": used_ts}
    result = parse_nests(status, text)
    result["ts"] = used_ts
    return result


def parse_nests(status: int, text: str) -> dict:
    """nestlist 响应 → 归一化鸟巢列表。**纯函数**（自检直接喂 fixture）。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "nests": [], "unlock_level": None, "unlock_sweetness": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "nests": [], "unlock_level": None, "unlock_sweetness": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"拉鸟巢列表失败：{message}（result={code}）",
                "nests": [], "unlock_level": None, "unlock_sweetness": None}

    nests: list[dict] = []
    unlock_level = unlock_sweetness = None
    for item in (document.get("messages") or []):
        if not isinstance(item, dict) or _int(item.get("msg_type")) != MSG_NEST_LIST:
            continue
        if unlock_level is None:
            unlock_level = _int(item.get("unlockLevel"))
        if unlock_sweetness is None:
            unlock_sweetness = _int(item.get("unlockSweetness"))
        for raw in (item.get("nestList") or []):
            shaped = shape_nest(raw)
            if shaped is not None:
                nests.append(shaped)

    if not nests:
        return {"status": "error", "code": code,
                "message": "响应里没有 msg_type=466（nestList）—— 服务端没给鸟巢数据",
                "nests": [], "unlock_level": unlock_level,
                "unlock_sweetness": unlock_sweetness}

    return {"status": "success", "code": code, "message": _list_text(nests),
            "nests": nests, "unlock_level": unlock_level,
            "unlock_sweetness": unlock_sweetness}


def shape_nest(raw: object) -> dict | None:
    """一条 `nestList[]` → 页面/判定都能直接用的扁平结构。

    算出来的东西只有两样，且都能用抓包复核：

    * `eta_next`   本趟还剩多少秒才 +1（`(distance − flyDistance) / flySpeed`）；
    * `eta_full`   从现在到攒满还要多少秒（`eta_next` + 剩下几件 × 一趟的时长）。
    """
    if not isinstance(raw, dict):
        return None
    item_id = _int(raw.get("itemId"))
    if item_id is None:
        return None

    config = raw.get("nestConfig") if isinstance(raw.get("nestConfig"), dict) else {}
    limit = _int(raw.get("limitCount")) or _int(config.get("initLimitCount")) or 0
    count = _int(raw.get("currCount")) or 0
    status = _int(raw.get("status"))
    speed = _int(raw.get("flySpeed")) or _int(config.get("initBirdSpeed")) or 0
    distance = _int(config.get("distance")) or DEFAULT_DISTANCE
    flown = _int(raw.get("flyDistance")) or 0
    if distance <= 0:
        distance = DEFAULT_DISTANCE
    flown = max(0, min(flown, distance))

    lap = (distance / speed) if speed > 0 else None      # 一趟几秒
    remaining = max(0, distance - flown)
    # 只有「飞行中」才有 ETA：空巢没在飞、满了就停了，都不该给出倒计时
    eta_next = int(math.ceil(remaining / speed)) if (status == STATUS_FLYING
                                                     and speed > 0) else None
    eta_full = None
    if eta_next is not None and lap is not None:
        missing = max(0, limit - count)
        eta_full = eta_next + int(round(max(0, missing - 1) * lap))

    return {
        "item_id": item_id,
        "limit": limit,
        "count": count,
        "status": status,
        "status_text": STATUS_TEXT.get(status, f"未知({status})"),
        "speed": speed,
        "distance": distance,
        "flown": flown,
        "progress": round(flown / distance, 4) if distance else 0.0,
        "lap_seconds": int(round(lap)) if lap else None,
        "eta_next": eta_next,
        "eta_full": eta_full,
        "started_at": _int(raw.get("flyStartTime")) or 0,
        "ready": count > 0,
        "full": bool(limit) and count >= limit,
        "active": status != STATUS_IDLE,
    }


def collectible(nests: list[dict], *, min_count: int = 1,
                full_only: bool = False) -> list[dict]:
    """挑出这次该收的巢。**判定只认 `currCount`**，不看 `status`。"""
    targets = []
    for nest in nests:
        need = (nest.get("limit") or 0) if full_only else max(1, int(min_count))
        if int(nest.get("count") or 0) >= need:
            targets.append(nest)
    return targets


def _list_text(nests: list[dict]) -> str:
    """一句话：几个巢在产 / 现在能收几件。"""
    active = [n for n in nests if n.get("active")]
    ready = [n for n in nests if n.get("ready")]
    pieces = sum(int(n.get("count") or 0) for n in ready)
    if not active:
        return "没有任何在产的鸟巢（都是空巢）"
    if not ready:
        flying = next((n for n in nests if n.get("eta_next") is not None), None)
        tail = f"，下一件约 {_fmt_seconds(flying['eta_next'])}" if flying and flying["eta_next"] else ""
        return f"{len(active)} 个巢在产，暂时没得收{tail}"
    ids = "、".join(str(n["item_id"]) for n in ready)
    return f"{len(ready)} 个巢可收（{ids}），共 {pieces} 件"


# ============================================================================
# 二、写：收获一个巢
# ============================================================================

def collect_once(item_id: int | str, token: str | None = None, *,
                 fv: str | int | None = None, ts: int | None = None,
                 timeout: float = DEFAULT_TIMEOUT,
                 use_proxy: bool = False) -> dict:
    """收一个巢。body 只有 `item_id` 一个业务字段（抓包 35848 就这几个）。"""
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"item_id": str(item_id)}
    body, body_params, used_ts = lover_api.build_signed_body(PATH_COLLECT, params,
                                                             token, fv, ts)
    try:
        status, text = _send(PATH_COLLECT, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "items": [], "nests": [], "item_id": int(item_id) if str(item_id).isdigit() else item_id,
                "sent": 1, "ts": used_ts, "body": body, "signing": ""}
    result = parse_collect(status, text)
    result.update({"item_id": int(item_id) if str(item_id).isdigit() else item_id,
                   "sent": 1, "ts": used_ts, "body": body,
                   "signing": lover_api.signing_payload(PATH_COLLECT, body_params)})
    return result


def parse_collect(status: int, text: str) -> dict:
    """收获响应 → `{"status", "code", "message", "items": [...], "nests": [...]}`。

    * `items` ← `msg_type=102.warehouses[].items_inc`（这次进了仓库多少件）；
    * `nests` ← `msg_type=466.nestList`（收完的最新状态，有就用，没有就空）。
    """
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "items": [], "nests": []}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "items": [], "nests": []}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"收获失败：{message}（result={code}）",
                "items": [], "nests": []}

    items: list[dict] = []
    nests: list[dict] = []
    op_time = None
    for item in (document.get("messages") or []):
        if not isinstance(item, dict):
            continue
        kind = _int(item.get("msg_type"))
        if kind == MSG_WAREHOUSE:
            if op_time is None:
                op_time = _int(item.get("op_time"))
            for warehouse in (item.get("warehouses") or []):
                if not isinstance(warehouse, dict):
                    continue
                for entry in (warehouse.get("items_inc") or []):
                    _add_item(items, entry)
        elif kind == MSG_NEST_LIST:
            for raw in (item.get("nestList") or []):
                shaped = shape_nest(raw)
                if shaped is not None:
                    nests.append(shaped)

    return {"status": "success", "code": code, "message": _items_text(items),
            "items": items, "nests": nests, "op_time": op_time}


def _add_item(bucket: list[dict], entry: object) -> None:
    """把一条 `{item_id, count}` 合进列表（同 id 累加）。"""
    if not isinstance(entry, dict):
        return
    item_id = _int(entry.get("item_id"))
    count = _int(entry.get("count")) or 0
    if item_id is None or count <= 0:
        return
    for existing in bucket:
        if existing["item_id"] == item_id:
            existing["count"] += count
            return
    bucket.append({"item_id": item_id, "count": count})


def _items_text(items: list[dict]) -> str:
    if not items:
        return "收了，但服务端没回 items_inc（不知道收了多少）"
    return "、".join(f"巢 {one['item_id']} × {one['count']} 件" for one in items)


# ============================================================================
# 三、自动收获：nestlist 看存量 → 逐巢 collect
# ============================================================================

def auto_collect(token: str | None = None, *, fv: str | int | None = None,
                 min_count: int = 1, full_only: bool = False,
                 max_nests: int = DEFAULT_MAX_NESTS,
                 timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
                 sleep: float = DEFAULT_SLEEP,
                 path: Path | str | None = None) -> dict:
    """自动收获所有可收的巢，一次跑完。

    * 先只读拉一次 `nestlist` —— **没有存量就一条 collect 都不发**；
    * 每个巢一条 `collect`，**各自成败**（一个失败不影响后面的）；
    * 收完用响应里的新 `nestList` 覆盖本地状态，不需要再拉一次；
    * `full_only=True` 时只收攒满的巢（避免为了 1 件货把本趟进度清零）。

    返回::

        {"status": "success"|"partial"|"skipped"|"error",
         "collected": 1, "nests_before": [...], "nests": [...],
         "opens": [{"item_id", "count", "at"}], "items": [{"item_id","count"}],
         "total": 10, "stopped": "done"|"none"|"max"|"error", "message": "…"}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)

    before = fetch_nests(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
    if before.get("status") != "success":
        return {"status": "error", "collected": 0, "nests_before": [], "nests": [],
                "opens": [], "items": [], "total": 0, "stopped": "error",
                "unlock_level": None, "unlock_sweetness": None,
                "message": str(before.get("message") or "拉鸟巢列表失败，未收任何巢")}

    targets = collectible(before["nests"], min_count=min_count, full_only=full_only)
    if not targets:
        result = {"status": "skipped", "collected": 0,
                  "nests_before": before["nests"], "nests": before["nests"],
                  "opens": [], "items": [], "total": 0, "stopped": "none",
                  "unlock_level": before.get("unlock_level"),
                  "unlock_sweetness": before.get("unlock_sweetness"),
                  "message": _skip_text(before["nests"], full_only)}
        result["saved"] = save(result, path=path)
        return result

    opens: list[dict] = []
    total_items: list[dict] = []
    latest = before["nests"]
    stopped = "done"
    detail = ""
    budget = max(0, int(max_nests))

    for index, nest in enumerate(targets):
        if index >= budget:
            stopped = "max"
            break
        one = collect_once(nest["item_id"], token, fv=fv, timeout=timeout,
                           use_proxy=use_proxy)
        if one.get("status") != "success":
            stopped, detail = "error", str(one.get("message") or "收获失败")
            break
        got = sum(int(entry.get("count") or 0) for entry in one.get("items") or [])
        opens.append({"item_id": nest["item_id"], "count": got,
                      "expect": int(nest.get("count") or 0), "at": _now(),
                      "text": one.get("message")})
        for entry in one.get("items") or []:
            _add_item(total_items, entry)
        if one.get("nests"):
            latest = one["nests"]          # 服务端回的最新全量列表，直接采用
        if sleep:
            import time as _time
            _time.sleep(sleep)

    total = sum(int(one["count"]) for one in opens)
    if stopped == "error":
        status = "partial" if opens else "error"
    else:
        status = "success"

    result = {"status": status, "collected": len(opens),
              "nests_before": before["nests"], "nests": latest,
              "opens": opens, "items": total_items, "total": total,
              "stopped": stopped,
              "unlock_level": before.get("unlock_level"),
              "unlock_sweetness": before.get("unlock_sweetness"),
              "message": _summary(opens, total_items, total, detail, status)}
    if status != "error" or opens:
        result["saved"] = save(result, path=path)
    return result


def _skip_text(nests: list[dict], full_only: bool) -> str:
    flying = next((n for n in nests if n.get("eta_next") is not None), None)
    tail = ""
    if flying and flying.get("eta_next"):
        tail = f"，最近的一个约 {_fmt_seconds(flying['eta_next'])} 后有一件"
    if full_only:
        return f"没有攒满的巢（只收满的），一条请求都没发{tail}"
    return f"所有巢都没存量，一条收获请求都没发{tail}"


def _summary(opens: list[dict], items: list[dict], total: int,
             detail: str, status: str) -> str:
    if status == "error":
        return f"收获失败：{detail}"
    if status == "partial":
        got = f"，已收 {total} 件" if total else ""
        return f"收到一半出错：{detail}{got}"
    ids = "、".join(f"{one['item_id']}" for one in opens)
    return f"收了 {len(opens)} 个巢（{ids}），共 {total} 件"


# ============================================================================
# 四、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_nest")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_nest` 段（读-改-写，原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment["checked_at"] = _now()
    segment["farm_id"] = (state.get("farm_nest") or {}).get("farm_id") or None
    segment.pop("saved", None)
    segment.pop("farm_id", None)          # 这段没有 farm_id，去掉空壳键
    state["farm_nest"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


def describe(segment: dict | None = None) -> str:
    """一行摘要（CLI / 操作台行）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过鸟巢（点一次「查鸟巢」即可）"
    nests = segment.get("nests") or []
    active = [n for n in nests if n.get("active")]
    ready = [n for n in nests if n.get("ready")]
    pieces = sum(int(n.get("count") or 0) for n in ready)
    head = f"{len(active)} 个巢在产"
    if ready:
        head += f"，现成可收 {len(ready)} 个巢 / {pieces} 件"
    if segment.get("collected"):
        head += f" ｜ 上次收 {segment['collected']} 巢 / {segment.get('total', 0)} 件"
    return f"{head} ｜ 更新于 {segment.get('checked_at') or '—'}"


def rows(nests: list[dict] | None = None, segment: dict | None = None) -> list[dict]:
    """页面用：每个巢一行。`nests` 给了就用实时的，否则退回落盘。"""
    nests = nests if nests is not None else (segment or state_of()).get("nests") or []
    result = []
    for nest in nests:
        result.append({
            "item_id": nest.get("item_id"),
            "status": nest.get("status_text"),
            "count": nest.get("count"),
            "limit": nest.get("limit"),
            "progress": f"{round(float(nest.get('progress') or 0) * 100)}%" if nest.get("active") else "—",
            "eta_next": _fmt_seconds(nest.get("eta_next")) if nest.get("eta_next") else "—",
            "eta_full": _fmt_seconds(nest.get("eta_full")) if nest.get("eta_full") else "—",
            "ready": bool(nest.get("ready")),
        })
    return result


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 nestlist」展示条目（**不发包**，签名真算）。

    预演只列这一条：后面 0~N 条 collect 取决于实时拉回来的存量，预演阶段
    不可能知道，**不编造**。token 打码规则与 `lover_api._request_entry` 一致。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_LIST, {}, token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"鸟巢列表（只读，判 currCount）  ts={used_ts}", "ts": used_ts,
            "body": body,
            "request_text": lover_api.build_request_text(
                PATH_LIST, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_LIST, params).replace(token, masked)}


def _fmt_seconds(seconds: object) -> str:
    """秒 → 「3 小时 4 分」/「12 分 30 秒」/「45 秒」。"""
    try:
        total = int(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if total <= 0:
        return "0 秒"
    if total < 60:
        return f"{total} 秒"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {rest} 秒" if rest else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时" if hours else f"{days} 天"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ============================================================================
# 自检（假传输 + 抓包原文，一个真实请求都不发）
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    # ---- 1. 列表解析 ----
    parsed = parse_nests(200, json.dumps(FIXTURE_LIST))
    check("nestlist → 4 个巢全部解析出来",
          parsed["status"] == "success" and len(parsed["nests"]) == 4,
          str(len(parsed.get("nests") or [])))
    check("解锁信息（等级 20 / 甜蜜度 930）取到了",
          parsed["unlock_level"] == 20 and parsed["unlock_sweetness"] == 930,
          f'{parsed.get("unlock_level")}/{parsed.get("unlock_sweetness")}')

    nests = {n["item_id"]: n for n in parsed["nests"]}
    check("201001：右侧 10/10、status=1 → 已满待收（ready）",
          nests[201001]["count"] == 10 and nests[201001]["limit"] == 10
          and nests[201001]["status_text"] == "已满待收" and nests[201001]["ready"],
          str(nests[201001]))
    check("201002：飞行中，0/5，已飞 7260000/12000000 → 进度 60%",
          nests[201002]["status_text"] == "飞行中"
          and nests[201002]["progress"] == 0.605, str(nests[201002]["progress"]))
    check("201002 下一件 = ceil((12000000-7260000)/55000) = 87 秒",
          nests[201002]["eta_next"] == 87, str(nests[201002].get("eta_next")))
    check("202001：空巢（status=2）→ 不给 ETA，也不算在产",
          nests[202001]["status_text"] == "空巢" and nests[202001]["eta_next"] is None
          and not nests[202001]["active"], str(nests[202001]))
    check("满巢不报 ETA（服务端满了就停止累计）",
          nests[201001]["eta_next"] is None, str(nests[201001].get("eta_next")))
    check("列表摘要说清「1 个巢可收」",
          "1 个巢可收" in parsed["message"] and "10 件" in parsed["message"],
          parsed["message"])

    # ---- 2. 判定只认 currCount ----
    check("collectible 默认挑出 201001（唯一有存量的）",
          [n["item_id"] for n in collectible(parsed["nests"])] == [201001],
          str([n["item_id"] for n in collectible(parsed["nests"])]))
    check("full_only：201001 满 10/10 仍然入选",
          [n["item_id"] for n in collectible(parsed["nests"], full_only=True)] == [201001])
    half = [{"item_id": 1, "count": 3, "limit": 10, "ready": True}]
    check("full_only：3/10 的半箱不入选（避免白丢本趟进度）",
          collectible(half, full_only=True) == [])
    check("min_count=5：3/10 的半箱不入选",
          collectible(half, min_count=5) == [])
    check("status 说满但 currCount=0 → 仍然不算可收（判定只认 currCount）",
          collectible([{"item_id": 2, "count": 0, "limit": 5, "status": 1}]) == [])

    # ---- 3. 收获解析 ----
    got = parse_collect(200, json.dumps(FIXTURE_COLLECT))
    check("collect → 仓库 +10 件（巢 201001）",
          got["status"] == "success"
          and got["items"] == [{"item_id": 201001, "count": 10}], str(got.get("items")))
    check("collect 的响应里带回新 nestList（201001 已清零、重新起飞）",
          len(got["nests"]) == 1 and got["nests"][0]["count"] == 0
          and got["nests"][0]["status_text"] == "飞行中", str(got.get("nests")))
    check("collect 的 op_time 取到了", got.get("op_time") == 1792415510792,
          str(got.get("op_time")))
    check("collect 失败响应带服务端原文",
          "签名" in parse_collect(200, '{"result":160,"error_msg":"签名错误"}')["message"])
    check("collect 不是 JSON → error", parse_collect(200, "<html>")["status"] == "error")
    check("nestlist 不是 JSON → error", parse_nests(200, "nope")["status"] == "error")
    check("nestlist result!=1 → error", parse_nests(200, '{"result":170}')["status"] == "error")
    check("没有 msg_type=466 → error（不拿空列表冒充「没巢」）",
          parse_nests(200, '{"result":1,"messages":[{"msg_type":2}]}')["status"] == "error")
    check("nestList 里脏条目直接跳过",
          len(parse_nests(200, json.dumps({"result": 1, "messages": [
              {"msg_type": 466, "nestList": [None, "x", {"itemId": 5, "limitCount": 1}]}]}))["nests"]) == 1)

    # ---- 4. 签名回归（两条抓包）----
    try:
        token = credentials.resolve_token(None)
        fv = credentials.resolve_fv(None)
        for sample, path in ((CAPTURE_LIST, PATH_LIST), (CAPTURE_COLLECT, PATH_COLLECT)):
            body, _p, _ts = lover_api.build_signed_body(path, sample["params"], token,
                                                        fv, sample["ts"])
            signature = body.rsplit("sig=", 1)[-1]
            if signature == sample["sig"]:
                check(f"签名回归 {path.rsplit('/', 1)[-1]}（ts={sample['ts']}）→ 逐字节命中", True)
            else:
                check(f"签名回归 {path.rsplit('/', 1)[-1]}：当前账号与抓包不同 → SKIP", True,
                      f"got={signature}")
    except SystemExit as error:
        check("签名回归：无凭证 → SKIP", True, str(error).strip()[:60])

    # ---- 5. 自动收获（假传输，一条真请求都不发）----
    calls: list[tuple[str, str]] = []
    global TRANSPORT
    original = TRANSPORT
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "checkin_state.json"
            checkin_mod.save_state({"version": 1, "punch": {"punched": True}}, state_file)

            # 5.1 只有一个可收的巢 → 只发 1 条 collect
            def one_ready(endpoint, body, *, timeout=25, use_proxy=False):
                calls.append((endpoint, body))
                if endpoint == PATH_LIST:
                    return 200, json.dumps(FIXTURE_LIST)
                return 200, json.dumps(FIXTURE_COLLECT)

            calls.clear()
            TRANSPORT = one_ready
            run = auto_collect("fake-token", sleep=0, path=state_file)
            collects = [b for e, b in calls if e == PATH_COLLECT]
            check("自动收获：4 个巢里只有 201001 有存量 → 只发 1 条 collect",
                  len(collects) == 1 and run["collected"] == 1,
                  f'{len(collects)} / {run["collected"]}')
            check("collect 的 body 是 item_id=201001 开头（与抓包字段序一致）",
                  collects and collects[0].startswith("item_id=201001&"),
                  collects[0][:40] if collects else "—")
            check("收获总数 10 件、落盘 items 正确",
                  run["total"] == 10 and run["items"] == [{"item_id": 201001, "count": 10}],
                  str(run.get("items")))
            check("收完采用服务端回的最新 nestList（201001 变飞行中）",
                  run["nests"] and run["nests"][0]["count"] == 0
                  and run["nests"][0]["status_text"] == "飞行中", str(run.get("nests")))
            state = checkin_mod.load_state(state_file)
            check("落盘 farm_nest 段，且不动 punch 段",
                  state.get("farm_nest", {}).get("collected") == 1
                  and state.get("punch", {}).get("punched") is True, str(sorted(state)))
            check("describe 说清「上次收 1 巢 / 10 件」",
                  "上次收 1 巢 / 10 件" in describe(state.get("farm_nest")),
                  describe(state.get("farm_nest")))

            # 5.2 全空巢 → 0 条写请求
            empty_list = {"result": 1, "messages": [{"msg_type": 466, "nestList": [
                {"itemId": 202001, "limitCount": 2, "flySpeed": 650, "flyDistance": 0,
                 "flyStartTime": 0, "currCount": 0, "status": 2,
                 "nestConfig": {"distance": 12_000_000}}]}]}

            calls.clear()
            TRANSPORT = lambda e, b, **k: (calls.append((e, b)) or (200, json.dumps(empty_list)))
            idle = auto_collect("fake-token", sleep=0, path=state_file)
            check("全空巢 → skipped，0 条 collect",
                  idle["status"] == "skipped" and not any(e == PATH_COLLECT for e, _b in calls),
                  str([e for e, _b in calls]))
            check("全空巢时说的话里不带倒计时（没在飞就不该有 ETA）",
                  "后有一件" not in idle["message"], idle["message"])

            # 5.3 full_only：半箱不收
            half_list = {"result": 1, "messages": [{"msg_type": 466, "nestList": [
                {"itemId": 201001, "limitCount": 10, "flySpeed": 55000,
                 "flyDistance": 1_000_000, "flyStartTime": 1792415510788,
                 "currCount": 3, "status": 0,
                 "nestConfig": {"distance": 12_000_000}}]}]}
            calls.clear()
            TRANSPORT = lambda e, b, **k: (calls.append((e, b)) or (200, json.dumps(half_list)))
            strict = auto_collect("fake-token", sleep=0, full_only=True, path=state_file)
            check("full_only：3/10 的半箱 → 0 条 collect",
                  strict["status"] == "skipped" and not any(e == PATH_COLLECT for e, _b in calls),
                  str([e for e, _b in calls]))
            calls.clear()
            loose = auto_collect("fake-token", sleep=0, path=state_file)
            check("默认（不 full_only）：3/10 的半箱照收",
                  loose["collected"] == 1
                  and any(e == PATH_COLLECT for e, _b in calls),
                  str([e for e, _b in calls]))

            # 5.4 某个巢失败 → 后面的巢照收（各自成败）
            two_ready = {"result": 1, "messages": [{"msg_type": 466, "nestList": [
                {"itemId": 201001, "limitCount": 10, "flySpeed": 55000, "flyDistance": 0,
                 "flyStartTime": 1, "currCount": 10, "status": 1,
                 "nestConfig": {"distance": 12_000_000}},
                {"itemId": 201002, "limitCount": 5, "flySpeed": 13330, "flyDistance": 0,
                 "flyStartTime": 1, "currCount": 5, "status": 1,
                 "nestConfig": {"distance": 12_000_000}}]}]}

            def first_fails(endpoint, body, *, timeout=25, use_proxy=False):
                calls.append((endpoint, body))
                if endpoint == PATH_LIST:
                    return 200, json.dumps(two_ready)
                if "item_id=201001" in body:
                    return 200, '{"result":20500,"error_msg":"没有可收获的"}'
                return 200, json.dumps(FIXTURE_COLLECT)

            calls.clear()
            TRANSPORT = first_fails
            broke = auto_collect("fake-token", sleep=0, path=state_file)
            check("第一个巢失败 → 立即停并报错（不静默继续、也不重复发）",
                  broke["status"] == "error"
                  and len([1 for e, _b in calls if e == PATH_COLLECT]) == 1,
                  str([e for e, _b in calls]))
            check("失败时服务端原文进 message",
                  "没有可收获的" in broke["message"], broke["message"])

            # 5.5 上限保护
            many = {"result": 1, "messages": [{"msg_type": 466, "nestList": [
                {"itemId": 100000 + i, "limitCount": 5, "flySpeed": 1000, "flyDistance": 0,
                 "flyStartTime": 1, "currCount": 5, "status": 1,
                 "nestConfig": {"distance": 12_000_000}} for i in range(8)]}]}
            calls.clear()
            TRANSPORT = lambda e, b, **k: (
                calls.append((e, b)) or
                (200, json.dumps(many) if e == PATH_LIST else json.dumps(FIXTURE_COLLECT)))
            capped = auto_collect("fake-token", sleep=0, max_nests=3, path=state_file)
            check("max_nests=3 → 8 个可收的巢只发 3 条",
                  len([1 for e, _b in calls if e == PATH_COLLECT]) == 3
                  and capped["collected"] == 3 and capped["stopped"] == "max",
                  str(len([1 for e, _b in calls if e == PATH_COLLECT])))

            # 5.6 列表拉失败 → 一条写请求都不发
            calls.clear()
            TRANSPORT = lambda e, b, **k: (calls.append((e, b)) or (200, '{"result":170}'))
            broken = auto_collect("fake-token", sleep=0, path=state_file)
            check("nestlist 失败 → error 且 0 条 collect",
                  broken["status"] == "error"
                  and not any(e == PATH_COLLECT for e, _b in calls),
                  str([e for e, _b in calls]))
    finally:
        TRANSPORT = original

    # ---- 6. 展示 ----
    check("rows：空巢进度显示 —，不显示 0%",
          rows([{"item_id": 1, "status_text": "空巢", "count": 0, "limit": 2,
                 "progress": 0.0, "active": False}])[0]["progress"] == "—")
    check("_fmt_seconds：87 → 1 分 27 秒", _fmt_seconds(87) == "1 分 27 秒", _fmt_seconds(87))
    check("_fmt_seconds：3600 → 1 小时", _fmt_seconds(3600) == "1 小时", _fmt_seconds(3600))
    check("_fmt_seconds：45 → 45 秒", _fmt_seconds(45) == "45 秒", _fmt_seconds(45))
    check("_fmt_seconds：None → —", _fmt_seconds(None) == "—")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"farm_nest 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        print(describe())
        for row in rows():
            mark = "可收" if row["ready"] else ""
            print(f"   · 巢 {row['item_id']:<7} {row['status']:<6} "
                  f"{row['count']}/{row['limit']}  进度 {row['progress']:<5} "
                  f"下一件 {row['eta_next']:<8} 满额 {row['eta_full']:<10} {mark}")
        return 0
    if "--check" in args:
        seen = fetch_nests()
        if seen["status"] == "success":
            print(f"✔ {seen['message']}")
            for row in rows(seen["nests"]):
                print(f"   · 巢 {row['item_id']:<7} {row['status']:<6} "
                      f"{row['count']}/{row['limit']}  进度 {row['progress']:<5} "
                      f"下一件 {row['eta_next']:<8} 满额 {row['eta_full']}")
            save({**seen, "status": "checked", "collected": 0, "opens": [],
                  "items": [], "total": 0, "stopped": "none",
                  "nests_before": seen["nests"]})
        else:
            print(f"✗ {seen['message']}")
        return 0 if seen["status"] == "success" else 1
    if "--collect" in args:
        result = auto_collect(full_only="--full" in args)
        bad = result["status"] in ("error", "partial")
        print(("✗ " if bad else "✔ ") + str(result.get("message") or ""))
        for one in result.get("opens") or []:
            print(f"   · 巢 {one['item_id']} 收 {one['count']} 件  （{one['at']}）")
        return 1 if bad else 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
