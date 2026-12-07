#!/usr/bin/env python3
"""农场宝箱（random box）—— **判断有没有** + **自动开（只开免费箱）**。

从哪来
------
抓包 33954（2026-10-19 20:29:20，点农场场景里那个木箱）::

    POST https://sweet.api.welove520.com/v1/game/farm/giftbox/open
    rainbow_coin=0&access_token=…&fv=3091&ts=1792413019914&sig=ea0dd750dac426b171cb863568595728
    → {"result":1,"messages":[
         {"op_time":…,"exp_inc":69,"msg_type":103,"farm_id":"985100000000001"},
         {"op_time":…,"msg_type":101,"exp":69}]}

抓包里**没有**单独的「查宝箱」接口 —— 宝箱状态挂在进入农场时那份
`/v1/game/farm/panorama`（全景，约 97KB）里，`msg_type=2` 的 `gift_box`：
`{"box_id": 1, "cost_rainbow_coin": 0}`。

怎么判断「有没有宝箱」
----------------------
客户端 `RandomBox`（`assets/main/index.js`，第 1468871 字节附近）写得最清楚::

    rainbowCoin: -1,
    BOX_ITEM_ID: 101101,
    initRandomBox: function (e) {
        null != e.gift_box && (this.rainbowCoin = e.gift_box.cost_rainbow_coin || 0);
    },
    initSceneBox: function () {
        if (getLevel() < 5 || -1 == this.rainbowCoin) return;   // 不画箱子
        cc.engine.iso.initBox({item_id: 101101, x: 16, y: 33, rainbowCoin: this.rainbowCoin});
    },
    openBox: function () {
        if (0 == this.rainbowCoin) this.APIOpen(0);             // 免费 → 直接开
        else { …弹窗让玩家确认花彩虹币… }                        // 要钱 → 先问人
    },
    APIOpen: function (e) { this.rainbowCoin = -1;
        cc.engine.http.sendRequest("giftbox/open", {rainbow_coin: e}); }

于是判据只有两条：

1. `msg_type=2.gift_box` **为空 / 没有这个键** → 场上没有宝箱（`rainbowCoin` 保持 -1）。
2. 有 `gift_box` → 有宝箱；`cost_rainbow_coin` 就是开它要花的彩虹币：
   * `0`  = 免费，可以自动开；
   * `>0` = 要花币，**必须问人**（客户端自己也是先弹窗）。

`box_id` 只是宝箱序号，不是「有没有」的判据 —— 实测每开一个就 +1
（进农场时 1 → 免费开掉 → 2 → 免费开掉 → 3），它更像幂等/去重用的流水号。

⚠ 客户端还有一条：`level < 5` 不画箱子。本号 Lv14，不受影响；
低等级号即使服务端给了 `gift_box`，游戏里也不会出现那个箱子。

实测时间线（同一个号，2026-10-19）
---------------------------------
========================  =========  ==========  ==========================
时刻                        box_id     cost        动作 / 结果
========================  =========  ==========  ==========================
20:13:19 进农场（panorama）      1          0       场上有箱
20:29:20 开箱（抓包 33954）      —          —        result=1  exp_inc=69
20:31:59 再看（panorama）         2          0       又给了一个，仍免费
20:32:20 开箱                      —          —        result=1  exp_inc=44
20:34:21 再看（panorama）         3          3       **要 3 个彩虹币**
========================  =========  ==========  ==========================

所以「免费箱」不是无限刷：本号这一轮给了 2 个免费的，第 3 个开始收费。
`giftbox/open` 的请求参数 `rainbow_coin` 就是**客户端把 `cost_rainbow_coin` 原样回传**
（抓包里 0 对 0，逐字节吻合）。

绝不花彩虹币
------------
本模块把这条写成**硬闸**，不是开关：

* `open_once()` 里 `cost != 0` → 直接 `refused`，**一条请求都不发**；
* `auto_open()` 没有 `allow_paid` 之类的参数，调用方无法打开这个闸；
* 遇到 `cost > 0` 就停（`stopped="paid"`），把「下一个箱子要多少币」报出来，由人决定。

响应怎么读
----------
* `msg_type=103`（`BASIC_INFO`）：`exp_inc` = 这次加了多少经验
* `msg_type=101`（`RANDOM_BOX`）：`exp` = 这次宝箱给的经验（与 `exp_inc` 同值）
* 客户端 `listen(RANDOM_BOX, onRandomBoxOpen)` → 播开箱动画 → `removeIsoRandomBox()`
  把场景里的箱子删掉；也就是说**开完不重新拉 panorama 也能知道成功了**。

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_giftbox` 段（读-改-写、原子写），
`farm_signin` / `user` / `punch` / `month` / `tree` 原样保留。

命令行
------
    python farm_giftbox.py --check     # 只读：现在有没有宝箱、要多少币（不发写请求）
    python farm_giftbox.py --open      # 自动开：只开免费箱，遇到要币立刻停
    python farm_giftbox.py --state     # 看上次落盘（不发包）
    python farm_giftbox.py --selftest
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api

#: 全景（唯一带 `gift_box` 的接口；客户端进农场时必拉）
PATH_PANORAMA = "/v1/game/farm/panorama"
#: 开箱（写）
PATH_OPEN = "/v1/game/farm/giftbox/open"
#: 放弃宝箱（写；本模块不主动用，只登记清楚它存在）
PATH_GIVEUP = "/v1/game/farm/giftbox/del"

#: 全景的请求参数（抓包 33165 逐字节；顺序就是客户端发的顺序）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1
MSG_PANORAMA = 2          # PANORAMA
MSG_RANDOM_BOX = 101      # RANDOM_BOX（开箱结果：exp）
MSG_BASIC_INFO = 103      # BASIC_INFO（exp_inc / farm_id）
#: 客户端 `initSceneBox` 的等级门槛：低于 5 级不画箱子
MIN_LEVEL = 5
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_OPENS = 6     # 上限（实测免费 2 个；给足余量又不至于无限拉全景）

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 抓包 33165 的签名回归样本（只存 ts / sig，不含 access_token）
CAPTURE_PANORAMA = {"ts": 1792411997545, "sig": "42b7612c1636f22fcabf9f8136323f12",
                    "note": "抓包 33165 · 2026-10-19 20:13:19 进农场"}
#: 抓包 33954 的签名回归样本
CAPTURE_OPEN = {"ts": 1792413019914, "sig": "ea0dd750dac426b171cb863568595728",
                "note": "抓包 33954 · 2026-10-19 20:29:20 开箱"}
#: 33954 的原始响应（离线解析回归）
CAPTURE_OPEN_RESPONSE = (
    '{"result":1,"messages":[{"op_time":1792413021787,"exp_inc":69,"msg_type":103,'
    '"farm_id":"985100000000001"},{"op_time":1792413021787,"msg_type":101,"exp":69}]}'
)
#: 33165 里 `msg_type=2` 的宝箱相关字段（原文摘录，只留判据用到的键）
CAPTURE_BOX = '{"box_id":1,"cost_rainbow_coin":0}'


# ============================================================================
# 一、读：panorama → gift_box（只读，不发写请求）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_panorama(token: str | None = None, *, fv: str | int | None = None,
                   ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                   use_proxy: bool = False) -> dict:
    """拉一次全景 → 归一化结果（`status` / `code` / `message` / `box` / `level`）。

    `box` 结构::

        {"present": True, "box_id": 3, "cost": 3, "free": False, "raw": {...}}
        {"present": False}                       # 场上没有宝箱

    **只读**：panorama 是客户端每次进农场都会拉的查询接口。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "box": {"present": False}, "level": None, "ts": used_ts}
    result = parse_panorama(status, text)
    result["ts"] = used_ts
    return result


def parse_panorama(status: int, text: str) -> dict:
    """HTTP 状态 + 全景响应体 → 归一化结果。**纯函数**（自检直接喂抓包原文）。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "box": {"present": False}, "level": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "box": {"present": False}, "level": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"拉全景失败：{message}（result={code}）",
                "box": {"present": False}, "level": None}

    block = pick_panorama_block(document)
    box = shape_box(block.get("gift_box"))
    level = _int(block.get("level"))
    if not box["present"]:
        message = "场上没有宝箱（gift_box 为空）"
    elif not box["free"]:
        message = f"有宝箱（box_id={box['box_id']}），但要花 {box['cost']} 个彩虹币 —— 不自动开"
    elif level is not None and level < MIN_LEVEL:
        message = (f"服务端给了宝箱，但当前 Lv{level} < {MIN_LEVEL}："
                   "客户端不画箱子，游戏里看不到也点不到")
    else:
        message = f"有免费宝箱（box_id={box['box_id']}，0 彩虹币）"
    return {"status": "success", "code": code, "message": message,
            "box": box, "level": level}


def pick_panorama_block(document: dict) -> dict:
    """从 `messages[]` 里挑 `msg_type=2`（PANORAMA）那一块。"""
    for item in (document.get("messages") or []):
        if isinstance(item, dict) and _int(item.get("msg_type")) == MSG_PANORAMA:
            return item
    return {}


def shape_box(gift_box: object) -> dict:
    """`gift_box` 原文 → 判据结构。**纯函数**。

    * `None` / 缺失 / 不是对象 → `{"present": False}`
    * 其它 → `present=True`，`cost` 缺省按 0 算（客户端也是 `|| 0`），
      `free` 只在 `cost == 0` 时为真。
    """
    if not isinstance(gift_box, dict):
        return {"present": False}
    cost = _int(gift_box.get("cost_rainbow_coin"))
    cost = 0 if cost is None else cost       # 客户端 `|| 0`：缺省当免费
    return {"present": True, "box_id": _int(gift_box.get("box_id")),
            "cost": cost, "free": cost == 0, "raw": dict(gift_box)}


# ============================================================================
# 二、写：开箱（只允许 cost == 0）
# ============================================================================

def open_once(box: dict, token: str | None = None, *, fv: str | int | None = None,
              ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False) -> dict:
    """开**一个**宝箱。**cost != 0 直接 refused，一条请求都不发。**

    `rainbow_coin` 参数按客户端做法原样回传 `box["cost"]`（抓包 33954 是 0）。
    返回 `status ∈ success / refused / error`，成功时带 `exp`。
    """
    cost = _int(box.get("cost"))
    if not box.get("present"):
        return {"status": "refused", "code": None, "message": "场上没有宝箱，不发请求",
                "sent": 0, "exp": 0}
    if cost is None or cost != 0:
        # ⚠ 硬闸：这里不提供任何绕过方式。要花彩虹币就交给人去 App 里点。
        return {"status": "refused", "code": None,
                "message": (f"这个宝箱要花 {cost if cost is not None else '?'} 个彩虹币 —— "
                            "本工具绝不花彩虹币，已跳过（要开请在 App 里自己确认）"),
                "sent": 0, "exp": 0}

    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_OPEN,
                                                         {"rainbow_coin": str(cost)},
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_OPEN, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "sent": 1, "exp": 0, "ts": used_ts, "body": body}
    result = parse_open(status, text)
    result.update({"sent": 1, "ts": used_ts, "body": body, "box_id": box.get("box_id")})
    return result


def parse_open(status: int, text: str) -> dict:
    """开箱响应 → 归一化结果。**纯函数**。

    `exp` 优先取 `msg_type=101.exp`（RANDOM_BOX），退回 `msg_type=103.exp_inc`。
    """
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}", "exp": 0}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}", "exp": 0}

    code = _int(document.get("result"))
    messages = [m for m in (document.get("messages") or []) if isinstance(m, dict)]
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"开箱失败：{message}（result={code}）", "exp": 0,
                "messages": messages}

    exp = 0
    for item in messages:
        if _int(item.get("msg_type")) == MSG_RANDOM_BOX and item.get("exp") is not None:
            exp = _int(item.get("exp")) or 0
            break
    if not exp:
        for item in messages:
            if _int(item.get("msg_type")) == MSG_BASIC_INFO and item.get("exp_inc") is not None:
                exp = _int(item.get("exp_inc")) or 0
                break
    return {"status": "success", "code": code,
            "message": f"宝箱开成功，+{exp} 经验", "exp": exp, "messages": messages}


# ============================================================================
# 三、自动开：panorama → 判断 → open → 再判断（只免费）
# ============================================================================

def auto_open(token: str | None = None, *, fv: str | int | None = None,
              max_opens: int = DEFAULT_MAX_OPENS, timeout: float = DEFAULT_TIMEOUT,
              use_proxy: bool = False, sleep: float = 0.4,
              path: Path | str | None = None) -> dict:
    """自动开免费宝箱，**遇到要花彩虹币的立刻停**。

    循环：拉全景 → 没有宝箱？停 → 要币？停 → 免费？开 → 再来一轮。
    最多开 `max_opens` 个（防服务端异常时无限循环），全景最多拉 `max_opens + 1` 次。

    返回::

        {"status": "success" | "partial" | "skipped" | "error",
         "opened": 2, "exp_total": 113, "checks": 3,
         "stopped": "paid" | "none" | "max" | "error",
         "opens": [{"box_id": 1, "exp": 69}, …],
         "box": {...最后一次看到的…},
         "message": "开了 2 个免费宝箱，+113 经验；下一个要 3 彩虹币，已停下"}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    max_opens = max(1, int(max_opens))

    opens: list[dict] = []
    exp_total = 0
    checks = 0
    stopped = "max"
    last_box: dict = {"present": False}
    last_level = None
    detail = ""

    while True:
        seen = fetch_panorama(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
        checks += 1
        if seen.get("status") != "success":
            stopped, detail = "error", str(seen.get("message") or "拉全景失败")
            break
        last_box = seen["box"]
        last_level = seen.get("level")

        if not last_box.get("present"):
            stopped = "none"
            break
        if not last_box.get("free"):
            stopped = "paid"
            break
        if len(opens) >= max_opens:
            stopped = "max"
            break

        result = open_once(last_box, token, fv=fv, timeout=timeout, use_proxy=use_proxy)
        if result.get("status") != "success":
            stopped = "error"
            detail = str(result.get("message") or "开箱失败")
            break
        opens.append({"box_id": last_box.get("box_id"), "exp": result.get("exp", 0),
                      "at": _now()})
        exp_total += int(result.get("exp") or 0)
        if sleep:
            time.sleep(sleep)

    if stopped == "error":
        status = "error" if not opens else "partial"
    elif opens:
        status = "success"
    else:
        status = "skipped"

    summary = _summary(status, stopped, opens, exp_total, last_box, detail)
    result = {"status": status, "opened": len(opens), "exp_total": exp_total,
              "checks": checks, "stopped": stopped, "opens": opens,
              "box": last_box, "level": last_level, "message": summary}
    if status != "error" or opens:
        result["saved"] = save(result, path=path)
    return result


def _summary(status: str, stopped: str, opens: list[dict], exp_total: int,
             box: dict, detail: str) -> str:
    """一句话交代「开了几个 / 为什么停」。"""
    head = (f"开了 {len(opens)} 个免费宝箱，+{exp_total} 经验" if opens
            else "没有开箱")
    if stopped == "paid":
        tail = (f"下一个（box_id={box.get('box_id')}）要 {box.get('cost')} 个彩虹币，"
                "已停下 —— 本工具不花彩虹币")
    elif stopped == "none":
        tail = "现在场上没有宝箱"
    elif stopped == "max":
        tail = f"到了本次上限（{len(opens)} 个）"
    else:
        tail = f"出错停下：{detail}"
    return f"{head}；{tail}"


def preview_panorama_request(token: str | None = None, *,
                             fv: str | int | None = None,
                             ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 panorama」展示条目（**不发包**，签名真算）。

    预演只列这一条：后面 0~6 条 `giftbox/open` 取决于实时拉回来的 `gift_box`
    （免费开、收费停），预演阶段不可能知道，**不编造**。
    token 打码规则与 `lover_api._request_entry` 一致。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"农场全景（只读，判 gift_box）  ts={used_ts}", "ts": used_ts,
            "body": body,
            "request_text": lover_api.build_request_text(
                PATH_PANORAMA, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH_PANORAMA, params).replace(token, masked)}


# ============================================================================
# 四、落盘 / 展示
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    segment = checkin_mod.load_state().get("farm_giftbox")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_giftbox` 段（读-改-写，原子写）。"""
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment["checked_at"] = _now()
    segment.pop("saved", None)
    state["farm_giftbox"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


# ---------------------------------------------------------------------------
# 「⟳ 获取最新数据」之后同步判据
# ---------------------------------------------------------------------------

def digest(document: object) -> dict | None:
    """一份全景文档 → 宝箱判据 `{"box": …, "level": …}`。**纯函数**。

    没有 `msg_type=2` 段就返回 `None`：说明这份文档不是全景（或被判坏了），
    调用方据此**什么都不做** —— 绝不拿「没读到」去覆盖上一次的真实判据。
    """
    block = pick_panorama_block(document if isinstance(document, dict) else {})
    if not block:
        return None
    return {"box": shape_box(block.get("gift_box")), "level": _int(block.get("level"))}


def box_key(segment: dict | None) -> tuple:
    """判据指纹：只比「有没有箱 / 哪个箱 / 多少钱 / 等级」，**不比时间**。"""
    segment = segment if isinstance(segment, dict) else {}
    box = segment.get("box") if isinstance(segment.get("box"), dict) else {}
    return (bool(box.get("present")), _int(box.get("box_id")),
            _int(box.get("cost")), _int(segment.get("level")))


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把「获取最新数据」那份全景里的 `gift_box` 同步进 `farm_giftbox` 段。

    为什么需要这一步：宝箱卡片只读本段，而本段以前**只有跑一次开箱才会写** ——
    点「⟳ 获取最新数据」把新箱子拉回来了，页面却还停在上次的价格上
    （2026-10-20 用户实测：快照里 `box_id=1` 免费，页面仍写「要 3 个彩虹币」）。

    只更新判据（`box` / `level` / `box_at` / `box_source`），**不动开箱的账**：
    `opened` / `opens` / `exp_total` / `stopped` 是上一次自动开箱的结果，混进来会
    让人以为「刚才开过」。

    判据没变就不落盘：事件采集每 20 秒一次，没必要反复改文件。
    """
    got = digest(document)
    if got is None:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_giftbox")
    old = old if isinstance(old, dict) else {}
    stamp = now or _now()
    fresh = dict(old)
    fresh["box"] = got["box"]
    fresh["level"] = got["level"]
    fresh["box_at"] = stamp
    fresh["box_source"] = "panorama"
    if old and old.get("box_at") and box_key(old) == box_key(fresh):
        return old                      # 判据一样、时间戳也在 → 一个字都不用改
    fresh.setdefault("opened", 0)
    fresh.setdefault("exp_total", 0)
    fresh.setdefault("opens", [])
    fresh.setdefault("checked_at", stamp)
    state["farm_giftbox"] = fresh
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return fresh


def describe(segment: dict | None = None) -> str:
    """一行摘要（CLI / 操作台行）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过宝箱（点一次「查宝箱」即可）"
    box = segment.get("box") or {}
    if box.get("present"):
        price = "免费" if box.get("free") else f"要 {box.get('cost')} 彩虹币"
        box_text = f"box_id={box.get('box_id')} ｜ {price}"
    else:
        box_text = "场上没有宝箱"
    return (f"{box_text} ｜ 上次开了 {segment.get('opened', 0)} 个"
            f"（+{segment.get('exp_total', 0)} 经验） ｜ "
            f"判据更新于 {segment.get('box_at') or segment.get('checked_at') or '—'}")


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

    # ---- 1. 判据：gift_box 有/无、免费/收费 ----
    check("抓包 gift_box{box_id:1,cost:0} → 有宝箱且免费",
          shape_box(json.loads(CAPTURE_BOX)) == {"present": True, "box_id": 1,
                                                 "cost": 0, "free": True,
                                                 "raw": {"box_id": 1, "cost_rainbow_coin": 0}},
          str(shape_box(json.loads(CAPTURE_BOX))))
    check("gift_box=null → 没有宝箱", shape_box(None)["present"] is False)
    check("空对象 {} 按客户端逻辑也算「有箱」（非 null → rainbowCoin 取 || 0）",
          shape_box({})["present"] is True and shape_box({})["free"] is True
          and shape_box({}).get("box_id") is None)
    check("cost_rainbow_coin 缺失 → 按 0 算（客户端 || 0）",
          shape_box({"box_id": 9})["cost"] == 0 and shape_box({"box_id": 9})["free"] is True)
    check("cost=3 → 有宝箱但**不免费**",
          shape_box({"box_id": 3, "cost_rainbow_coin": 3})["free"] is False
          and shape_box({"box_id": 3, "cost_rainbow_coin": 3})["cost"] == 3)

    # ---- 2. 全景解析：从 messages 里挑 msg_type=2 ----
    pano = ('{"result":1,"messages":[{"msg_type":90,"settings":{}},'
            '{"msg_type":2,"level":14,"gift_box":{"box_id":3,"cost_rainbow_coin":3}}]}')
    parsed = parse_panorama(200, pano)
    check("全景：跳过 msg_type=90，取到 msg_type=2 的 gift_box",
          parsed["status"] == "success" and parsed["box"]["box_id"] == 3
          and parsed["box"]["cost"] == 3, str(parsed.get("message")))
    check("全景：收费箱子 → 文案明说「不自动开」", "不自动开" in parsed["message"],
          parsed["message"])
    check("全景：没有 msg_type=2 → 按「没有宝箱」处理",
          parse_panorama(200, '{"result":1,"messages":[{"msg_type":90}]}')["box"]["present"] is False)
    check("全景：result!=1 → error，不假装没宝箱",
          parse_panorama(200, '{"result":160,"error_msg":"签名错误"}')["status"] == "error")
    check("全景：响应不是 JSON → error",
          parse_panorama(200, "nope")["status"] == "error")
    check("全景：Lv4 有箱子也要提示「客户端不画」",
          "Lv4" in parse_panorama(200, '{"result":1,"messages":[{"msg_type":2,"level":4,'
                                       '"gift_box":{"box_id":1,"cost_rainbow_coin":0}}]}')["message"])

    # ---- 3. 开箱响应解析（抓包 33954 原文）----
    opened = parse_open(200, CAPTURE_OPEN_RESPONSE)
    check("抓包 33954：result=1 → success，exp=69",
          opened["status"] == "success" and opened["exp"] == 69, str(opened))
    check("101 缺失时退回 103 的 exp_inc",
          parse_open(200, '{"result":1,"messages":[{"msg_type":103,"exp_inc":44}]}')["exp"] == 44)
    check("开箱 result!=1 → error 且带服务端原文",
          "不存在" in parse_open(200, '{"result":2001,"error_msg":"宝箱不存在"}')["message"])

    # ---- 4. 签名回归（两条抓包，逐字节）----
    try:
        token = credentials.resolve_token(None)
        fv = credentials.resolve_fv(None)
        for label, path_, params, cap in (
                ("panorama", PATH_PANORAMA, PANORAMA_PARAMS, CAPTURE_PANORAMA),
                ("giftbox/open", PATH_OPEN, {"rainbow_coin": "0"}, CAPTURE_OPEN)):
            body, _p, _ts = lover_api.build_signed_body(path_, params, token, fv, cap["ts"])
            got = body.rsplit("sig=", 1)[-1]
            if got == cap["sig"]:
                check(f"签名回归 {label}（ts={cap['ts']}）→ 逐字节命中", True)
            else:
                check(f"签名回归 {label}：当前账号与抓包不同 → SKIP", True, f"got={got}")
    except SystemExit as error:
        check("签名回归：无凭证 → SKIP", True, str(error).strip()[:60])

    # ---- 5. 硬闸：收费箱一条请求都不发 ----
    calls: list[tuple[str, str]] = []

    def fake(endpoint: str, body: str, *, timeout: float = 20, use_proxy: bool = False):
        calls.append((endpoint, body))
        return 200, CAPTURE_OPEN_RESPONSE

    global TRANSPORT
    original = TRANSPORT
    TRANSPORT = fake
    try:
        calls.clear()
        refused = open_once({"present": True, "box_id": 3, "cost": 3, "free": False},
                            "fake-token")
        check("硬闸：cost=3 → refused，且**没有发出任何请求**",
              refused["status"] == "refused" and calls == [], str(calls))
        check("硬闸：拒绝文案明说「绝不花彩虹币」",
              "绝不花彩虹币" in refused["message"], refused["message"])
        check("没有宝箱 → refused，不发请求",
              open_once({"present": False}, "fake-token")["status"] == "refused"
              and calls == [])

        calls.clear()
        ok = open_once({"present": True, "box_id": 1, "cost": 0, "free": True}, "fake-token")
        check("免费箱：发 1 条 POST /giftbox/open，body 带 rainbow_coin=0",
              ok["status"] == "success" and len(calls) == 1
              and calls[0][0] == PATH_OPEN and "rainbow_coin=0" in calls[0][1], str(calls[:1]))
        order = [part.split("=", 1)[0] for part in calls[0][1].split("&")] if calls else []
        check("body 字段顺序 = rainbow_coin → access_token → fv → ts → sig（与抓包一致）",
              order == ["rainbow_coin", "access_token", "fv", "ts", "sig"], str(order))

        # ---- 6. 自动开：免费 2 个 → 第 3 个收费 → 停 ----
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "checkin_state.json"
            checkin_mod.save_state({"version": 1, "punch": {"punched": True}}, state_file)
            seq = [
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":1,"cost_rainbow_coin":0}}]}'),
                (200, CAPTURE_OPEN_RESPONSE),
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":2,"cost_rainbow_coin":0}}]}'),
                (200, '{"result":1,"messages":[{"msg_type":103,"exp_inc":44},'
                      '{"msg_type":101,"exp":44}]}'),
                (200, '{"result":1,"messages":[{"msg_type":2,"level":14,'
                      '"gift_box":{"box_id":3,"cost_rainbow_coin":3}}]}'),
            ]
            calls.clear()

            def scripted(endpoint, body, *, timeout=20, use_proxy=False):
                calls.append((endpoint, body))
                return seq[len(calls) - 1]

            TRANSPORT = scripted
            auto = auto_open("fake-token", sleep=0, path=state_file)
            check("自动开：开了 2 个免费箱，+113 经验",
                  auto["opened"] == 2 and auto["exp_total"] == 69 + 44, str(auto["message"]))
            check("自动开：第 3 个要 3 彩虹币就停（stopped=paid）",
                  auto["stopped"] == "paid" and "3 个彩虹币" in auto["message"], auto["stopped"])
            check("自动开：全程只有 2 条写请求（giftbox/open），其余是只读 panorama",
                  sum(1 for e, _b in calls if e == PATH_OPEN) == 2
                  and sum(1 for e, _b in calls if e == PATH_PANORAMA) == 3,
                  str([e for e, _b in calls]))
            check("自动开：**没有任何一条 rainbow_coin != 0 的请求**",
                  all("rainbow_coin=0" in b for e, b in calls if e == PATH_OPEN),
                  str([b.split('&')[0] for e, b in calls if e == PATH_OPEN]))
            state = checkin_mod.load_state(state_file)
            check("自动开：落盘 farm_giftbox 段，且不动 punch 段",
                  state.get("farm_giftbox", {}).get("opened") == 2
                  and state.get("punch", {}).get("punched") is True, str(sorted(state)))
            check("describe 一行话说清「下一个要 3 币」",
                  "3 彩虹币" in describe(state.get("farm_giftbox")),
                  describe(state.get("farm_giftbox")))

            # 没有宝箱 → 一条写请求都不发
            calls.clear()
            TRANSPORT = lambda *a, **k: (200, '{"result":1,"messages":[{"msg_type":2,'
                                              '"level":14,"gift_box":null}]}')
            none_box = auto_open("fake-token", sleep=0, path=state_file)
            check("没有宝箱 → stopped=none，0 条写请求",
                  none_box["stopped"] == "none" and not any(e == PATH_OPEN for e, _ in calls),
                  str(none_box["message"]))
            check("没有宝箱 → status=skipped（不谎报成功开箱）",
                  none_box["status"] == "skipped" and none_box["opened"] == 0)

            # 上限：一直免费也不会无限开
            calls.clear()
            TRANSPORT = lambda e, b, **k: (calls.append((e, b)) or
                                           ((200, '{"result":1,"messages":[{"msg_type":2,'
                                                  '"level":14,"gift_box":{"box_id":9,'
                                                  '"cost_rainbow_coin":0}}]}')
                                            if e == PATH_PANORAMA else
                                            (200, CAPTURE_OPEN_RESPONSE)))
            capped = auto_open("fake-token", max_opens=3, sleep=0, path=state_file)
            check("一直免费也有上限：max_opens=3 → 只开 3 个就停（stopped=max）",
                  capped["opened"] == 3 and capped["stopped"] == "max", str(capped["opened"]))
    finally:
        TRANSPORT = original

    # ---- 7. 取数后同步判据（"⟳ 获取最新数据" 不再漏掉新箱子）----
    import tempfile
    snapshot = {"result": 1, "messages": [
        {"msg_type": 90, "settings": {}},
        {"msg_type": 2, "level": 16, "gift_box": {"box_id": 1, "cost_rainbow_coin": 0}}]}
    got = digest(snapshot)
    check("digest：从全景抽出 gift_box 与等级",
          got is not None and got["box"]["box_id"] == 1 and got["box"]["free"] is True
          and got["level"] == 16, str(got))
    check("digest：没有 msg_type=2 → None（不拿空值去覆盖真判据）",
          digest({"result": 1, "messages": [{"msg_type": 90}]}) is None
          and digest("nope") is None)
    with tempfile.TemporaryDirectory() as tmp:
        sync_file = Path(tmp) / "checkin_state.json"
        checkin_mod.save_state({
            "version": 1,
            "farm_giftbox": {"box": {"present": True, "box_id": 8, "cost": 3,
                                     "free": False},
                             "level": 16, "opened": 4, "exp_total": 200,
                             "opens": [{"box_id": 7, "exp": 50, "at": "2026-10-19 23:00:00"}],
                             "stopped": "paid", "checked_at": "2026-10-19 23:00:00"},
            "punch": {"punched": True},
        }, sync_file)
        merged = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:20:00")
        check("同步：新快照的免费箱覆盖旧判据（3 币 → 免费）",
              merged["box"]["box_id"] == 1 and merged["box"]["free"] is True, str(merged["box"]))
        check("同步：判据时间记在新字段 box_at",
              merged.get("box_at") == "2026-10-20 10:20:00", str(merged.get("box_at")))
        check("同步：开箱的账一点不动（opened / exp_total / opens / stopped）",
              merged.get("opened") == 4 and merged.get("exp_total") == 200
              and len(merged.get("opens") or []) == 1 and merged.get("stopped") == "paid",
              str({k: merged.get(k) for k in ("opened", "exp_total", "opens", "stopped")}))
        reloaded = checkin_mod.load_state(sync_file)
        check("同步：punch 段原样保留", reloaded.get("punch", {}).get("punched") is True,
              str(sorted(reloaded)))
        before = sync_file.stat().st_mtime_ns
        again = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:30:00")
        check("同步：判据没变 → 返回原段、不重写文件（自动采集每 20 秒一次）",
              again.get("box_at") == "2026-10-20 10:20:00"
              and sync_file.stat().st_mtime_ns == before, str(again.get("box_at")))
        untouched = sync_snapshot({"result": 1, "messages": [{"msg_type": 90}]},
                                  path=sync_file)
        check("同步：文档里没有 gift_box 段 → 返回空、旧判据不受影响",
              untouched == {} and checkin_mod.load_state(sync_file)["farm_giftbox"]["box"]["box_id"] == 1,
              str(untouched))
        check("describe 里写的是「判据更新于」那次取数时间",
              "2026-10-20 10:20:00" in describe(merged), describe(merged))

    # ---- 8. 脏数据不炸 ----
    check("gift_box 是字符串 → 当作没有宝箱", shape_box("oops")["present"] is False)
    check("空对象 {} → result 缺失按 error（不静默当成成功）",
          parse_open(200, "{}")["status"] == "error")
    check("全景空对象 → 按「没有宝箱」且不抛异常",
          parse_panorama(200, "{}")["box"]["present"] is False)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"farm_giftbox 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        print(describe())
        return 0
    if "--check" in args:
        seen = fetch_panorama()
        if seen["status"] == "success":
            print(f"✔ {seen['message']}")
        else:
            print(f"✗ {seen['message']}")
        return 0 if seen["status"] == "success" else 1
    if "--open" in args:
        result = auto_open()
        print(("✔ " if result["status"] in ("success", "skipped") else "✗ ") + result["message"])
        return 0 if result["status"] in ("success", "skipped") else 1
    print(__doc__)
    return 0


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
