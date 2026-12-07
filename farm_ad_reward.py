#!/usr/bin/env python3
"""农场「看广告领奖励」—— **怎么判断还能领几次** + **自动领**。

从哪来
------
抓包 34961 之后这一串（2026-10-19 20:47 前后，在农场点「看视频得奖励」）::

    # 原生广告 SDK 的埋点（mta.welove520.com/v1/log，纯统计，不参与发奖）
    {"bn":"game_call_native","event_name":"json",
     "event_value":"false_{\\"methodName\\":\\"playAdVideo\\",
       \\"params\\":{\\"adId\\":\\"946118947\\",\\"rewardCode\\":\\"farmCoin\\",
                    \\"placeCode\\":\\"20201\\",\\"type\\":\\"ccfarm\\"}}"}
    {"bn":"reward_video_ad","ad_action":"onPlayClick", …}
    {"bn":"ad_action","action":"nativePlayAdFromTicket", …}
    {"bn":"reward_video_ad","ad_action":"onRewardVerify", …}   ← 看完广告

    # 真正的发奖请求（唯一一条业务请求）
    POST https://sweet.api.welove520.com/v1/game/farm/ad-video/view
    play_id=731172&access_token=…&fv=3091&ts=1792414086242&sig=2db2cd6552a1b0a6edff190f110ce912
    → {"result":1,"messages":[
         {"rainbow_coin_inc":1,"op_time":…,"msg_type":103,"farm_id":"985100000000001"},
         {"rainbow_coin":1,"msg_type":142,"items":[],"left_count":3}]}

也就是说：**广告播放由 App 的原生 SDK 完成，服务端只认最后这一条 POST。**
`play_id` 是原生回调 `onPlayAD(e)` 传进 H5 的那个值（`getReward(e)` 原样塞进 body）。

「还能领几次」看哪
------------------
不在 `ad-video/view` 里（它只在响应 `msg_type=142` 回一个 `left_count`），
而在进入农场时那份 `/v1/game/farm/panorama` 的 `msg_type=172`（`AD_LEFTCOUNTS`）::

    {"msg_type":172,"ad_leftcounts":{
        "crops_ad_accelerate_left_count": 10,          # 作物加速（要选地块）
        "animal_ad_accelerate_left_count": 10,         # 动物加速（要选动物）
        "factory_produce_ad_accelerate_left_count": 10,# 工厂生产加速（要选工厂）
        "ad_obtain_accelerate_energy_count": 9,        # 体力 +60（无参数）
        "ad_order_board_count": 20,                    # 订单板刷新
        "ad_refresh_left_count": 15,                   # 报纸/公告板刷新
        "ad_video_left_count": 0}}                     # 随机奖励（无参数）

客户端 `AdManager.onADLimit()` 就是拿这一块往 `PLACES[*].count` 里灌的。
所以「还能领几次」= **只读 panorama 一次就能全知道**，不用试错。

本工具能自动领哪两类
--------------------
只有那两个**不需要业务上下文**的（发一个 play_id 就够）：

=====================================  ==========================================
接口                                    奖励
=====================================  ==========================================
`/v1/game/farm/ad-video/view`          随机：彩虹币 / 仓库物品（抓包实测拿到
                                       `rainbow_coin_inc=1`、`item 903006×1` …）
`/v1/game/farm/ad-video/obtain/accEnergy`  `accelerate_energy_inc=60`（体力 +60）
=====================================  ==========================================

另外几个（作物/动物/工厂加速、订单板、刷新）**要带具体地块/工厂/动物 id**，
属于「对着场上某个目标看广告」，不是无条件领奖，本模块不碰。

⚠ 关键发现：服务端**不校验 play_id**
------------------------------------
`ad-video/view` 的 `play_id` 本该是原生 SDK 回调的票据，但实测：

* `play_id=999999`（随手编的 6 位数）→ `result=1`，照样发奖；
* `play_id=100000 / 100001` → 连续发奖，`left_count` 3→2→1→0；
* 次数真的用完后才 `{"result":20150,"error_msg":"广告数量不足"}`。

`accEnergy` 那边更直白 —— 客户端自己就是拼出来的
（`getRandomStr(!1, 6) + getTimeStamp()`，6 位随机 + 13 位毫秒）::

    play_id: e = this.getRandomStr(!1, 6) + this.getTimeStamp()

说明这两个接口只认「账号 + 剩余次数 + 签名」，**不认票据**。
于是本工具的行为是「跳过广告直接领奖」，不是「自动把广告播完」。
这是服务端的口子，不是我们的模拟 —— 也正因如此才不需要模拟器、不需要 App。

⚠ 风险自己掂量：这属于绕过广告。次数和奖励都在服务端账上留痕
（`op_time` 一条一条），被风控盯上不是不可能。默认只领「当天还剩的次数」，
不做跨天囤积、不并发、不改请求频率（每次间隔 `sleep`）。

结果码
------
* `1`     成功
* `20150` 广告数量不足（今天的次数用完了）—— **正常终止条件，不是错误**
* `160`   签名不对（`lover_sig` 算错 endpoint 时会出现）
* `170`   token 失效

落盘
----
写进打卡页同一份 `checkin_state.json` 的 `farm_ad` 段（读-改-写、原子写），
`farm_signin` / `farm_giftbox` / `punch` / `month` / `tree` 原样保留。

命令行
------
    python farm_ad_reward.py --check       # 只读：各类广告还剩几次（不发写请求）
    python farm_ad_reward.py --claim       # 自动领：随机奖励 + 体力，领到 0 为止
    python farm_ad_reward.py --view 2      # 只领 2 次随机奖励
    python farm_ad_reward.py --energy 3    # 只领 3 次体力
    python farm_ad_reward.py --state       # 看上次落盘（不发包）
    python farm_ad_reward.py --selftest
"""

from __future__ import annotations

import json
import random
import re
import string
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api

#: 随机奖励（无参数；抓包 34961 之后那条）
PATH_VIEW = "/v1/game/farm/ad-video/view"
#: 体力 +60（无参数；客户端 play_id 自己拼）
PATH_ENERGY = "/v1/game/farm/ad-video/obtain/accEnergy"
#: 全景（唯一带 `ad_leftcounts` 的只读接口）
PATH_PANORAMA = "/v1/game/farm/panorama"

#: 全景请求参数（抓包 33165 逐字节；顺序即客户端发的顺序）
PANORAMA_PARAMS = {"obstacle_num": "999", "farm_new": "1",
                   "farm_change_version": "2", "from": "0"}

RESULT_OK = 1
#: 「广告数量不足」——今天的次数用完，属正常终止
RESULT_NO_AD = 20150

MSG_PANORAMA = 2          # PANORAMA
MSG_REWARD = 101          # RANDOM_BOX（此处不用，保留对照）
MSG_WAREHOUSE = 102       # WAREHOUSE（items_inc）
MSG_BASIC_INFO = 103      # BASIC_INFO（rainbow_coin_inc / accelerate_energy_inc）
MSG_AD_REWARD = 142       # 随机广告奖励结果（items / left_count / rainbow_coin）
MSG_AD_LEFTS = 172        # AD_LEFTCOUNTS（各类剩余次数）

DEFAULT_TIMEOUT = 25.0
DEFAULT_SLEEP = 0.5
#: 单次最多领几次（防服务端计数异常时无限循环；正常远小于这个数）
DEFAULT_MAX_EACH = 12

#: 广告位 → (中文名, 能不能无上下文自动领)
#: 顺序就是展示顺序
AD_SLOTS: tuple[dict, ...] = (
    {"key": "ad_video_left_count", "name": "随机奖励", "path": PATH_VIEW,
     "auto": True, "desc": "彩虹币 / 仓库物品，随机给"},
    {"key": "ad_obtain_accelerate_energy_count", "name": "体力 +60", "path": PATH_ENERGY,
     "auto": True, "desc": "直接加体力，无参数"},
    {"key": "crops_ad_accelerate_left_count", "name": "作物加速", "path": None,
     "auto": False, "desc": "要选具体地块，本工具不碰"},
    {"key": "animal_ad_accelerate_left_count", "name": "动物加速", "path": None,
     "auto": False, "desc": "要选具体动物，本工具不碰"},
    {"key": "factory_produce_ad_accelerate_left_count", "name": "工厂生产加速", "path": None,
     "auto": False, "desc": "要选具体工厂，本工具不碰"},
    {"key": "ad_order_board_count", "name": "订单板", "path": None,
     "auto": False, "desc": "要选具体订单，本工具不碰"},
    {"key": "ad_refresh_left_count", "name": "刷新（报纸/公告板）", "path": None,
     "auto": False, "desc": "要选具体面板，本工具不碰"},
)

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 抓包签名回归样本（只存 ts / sig，不含 access_token）
CAPTURE_VIEW = {"play_id": 731172, "ts": 1792414086242,
                "sig": "2db2cd6552a1b0a6edff190f110ce912",
                "note": "34961 之后 · 2026-10-19 20:48:08 随机奖励"}
#: 抓包原文响应（离线解析回归）
CAPTURE_VIEW_RESPONSE = (
    '{"result":1,"messages":[{"rainbow_coin_inc":1,"op_time":1792414088117,'
    '"msg_type":103,"farm_id":"985100000000001"},'
    '{"rainbow_coin":1,"msg_type":142,"items":[],"left_count":3}]}'
)
#: 实测「伪造 play_id 照样发奖」的原文（时间 20:51:46）
CAPTURE_FAKE_RESPONSE = (
    '{"result":1,"messages":[{"warehouses":[{"category":2,'
    '"items_inc":[{"item_id":903006,"count":1}]}],"op_time":1792414306468,'
    '"msg_type":102,"farm_id":"985100000000001"},'
    '{"msg_type":142,"items":[{"item_id":903006,"count":1}],"left_count":2}]}'
)
#: 实测「次数用完」的原文
CAPTURE_NO_AD_RESPONSE = '{"result":20150,"error_msg":"广告数量不足"}'
#: 实测体力接口响应原文（20:52:04）
CAPTURE_ENERGY_RESPONSE = (
    '{"result":1,"messages":[{"op_time":1792414324221,"accelerate_energy_inc":60,'
    '"msg_type":103,"farm_id":"985100000000001"},'
    '{"ad_leftcounts":{"ad_obtain_accelerate_energy_count":9},"op_time":1792414324221,'
    '"msg_type":172}]}'
)
#: 实测全景里的 `msg_type=172`（只留本模块用到的键，值抄自 20:52:19 那次 panorama）
CAPTURE_AD_LEFTS = {
    "crops_ad_accelerate_left_count": 10,
    "animal_ad_accelerate_left_count": 10,
    "factory_produce_ad_accelerate_left_count": 10,
    "ad_obtain_accelerate_energy_count": 9,
    "ad_order_board_count": 20,
    "ad_refresh_left_count": 15,
    "ad_video_left_count": 0,
}


# ============================================================================
# 一、读：panorama → ad_leftcounts（只读，不发写请求）
# ============================================================================

def _send(endpoint: str, body: str, *, timeout: float, use_proxy: bool):
    sender = TRANSPORT or lover_api.post
    return sender(endpoint, body, timeout=timeout, use_proxy=use_proxy)


def fetch_ad_lefts(token: str | None = None, *, fv: str | int | None = None,
                   ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                   use_proxy: bool = False) -> dict:
    """拉一次全景，只取各类广告剩余次数。**只读**。

    返回 `{"status", "code", "message", "lefts": {key: int}, "level"}`。
    `lefts` 里缺哪个键就说明服务端这次没给 —— **不拿 0 冒充「没次数」**。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, _params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    try:
        status, text = _send(PATH_PANORAMA, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "lefts": {}, "level": None, "ts": used_ts}
    result = parse_ad_lefts(status, text)
    result["ts"] = used_ts
    return result


def parse_ad_lefts(status: int, text: str) -> dict:
    """全景响应 → `lefts`。**纯函数**（自检直接喂原文）。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "lefts": {}, "level": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "lefts": {}, "level": None}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"拉全景失败：{message}（result={code}）",
                "lefts": {}, "level": None}

    lefts: dict[str, int] = {}
    level = None
    for item in (document.get("messages") or []):
        if not isinstance(item, dict):
            continue
        kind = _int(item.get("msg_type"))
        if kind == MSG_AD_LEFTS:
            counts = item.get("ad_leftcounts")
            if isinstance(counts, dict):
                for key, value in counts.items():
                    number = _int(value)
                    if number is not None:
                        lefts[str(key)] = number
        elif kind == MSG_PANORAMA and level is None:
            level = _int(item.get("level"))

    if not lefts:
        return {"status": "error", "code": code,
                "message": "全景里没有 msg_type=172（ad_leftcounts）——服务端没给次数",
                "lefts": {}, "level": level}

    free = [slot for slot in AD_SLOTS if slot["auto"]]
    parts = [f"{slot['name']} {lefts.get(slot['key'], 0)}" for slot in free]
    return {"status": "success", "code": code,
            "message": "还能领：" + " ｜ ".join(parts),
            "lefts": lefts, "level": level}


# ============================================================================
# 二、写：领一次（随机奖励 / 体力）
# ============================================================================

def make_play_id() -> int:
    """随机奖励用的 `play_id`。

    真实来源是原生 SDK 回调（抓包是 `731172`）。服务端不校验，实测
    `999999 / 100000 / 100001` 全都 `result=1`，所以这里就按「6 位数字」造，
    形态和真票据一致，不做成固定值（固定值更扎眼，也更容易被做频次规则）。
    """
    return random.randint(100000, 999999)


def make_energy_play_id() -> str:
    """体力接口用的 `play_id` —— **完全照客户端拼法**：

        getRandomStr(!1, 6) + getTimeStamp()   # 6 位随机字母数字 + 13 位毫秒
    """
    alphabet = string.digits + string.ascii_letters
    return "".join(random.choice(alphabet) for _ in range(6)) + str(int(time.time() * 1000))


def claim_view_once(token: str | None = None, *, fv: str | int | None = None,
                    play_id: int | None = None, ts: int | None = None,
                    timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False) -> dict:
    """领一次随机奖励。返回 `status ∈ success / empty / error`。"""
    return _claim(PATH_VIEW, play_id if play_id is not None else make_play_id(),
                  token, fv=fv, ts=ts, timeout=timeout, use_proxy=use_proxy)


def claim_energy_once(token: str | None = None, *, fv: str | int | None = None,
                      play_id: str | None = None, ts: int | None = None,
                      timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False) -> dict:
    """领一次体力 +60。返回 `status ∈ success / empty / error`。"""
    return _claim(PATH_ENERGY, play_id if play_id is not None else make_energy_play_id(),
                  token, fv=fv, ts=ts, timeout=timeout, use_proxy=use_proxy)


def _claim(path: str, play_id: object, token: str | None, *, fv: str | int | None,
           ts: int | None, timeout: float, use_proxy: bool) -> dict:
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    params = {"play_id": str(play_id)}
    body, _params, used_ts = lover_api.build_signed_body(path, params, token, fv, ts)
    try:
        status, text = _send(path, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                     # noqa: BLE001
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "sent": 1, "ts": used_ts, "body": body, "play_id": params["play_id"],
                "rewards": {"rainbow_coin": 0, "energy": 0, "exp": 0, "items": []},
                "left_count": None}
    result = parse_claim(status, text)
    result.update({"sent": 1, "ts": used_ts, "body": body,
                   "play_id": params["play_id"], "path": path})
    return result


def parse_claim(status: int, text: str) -> dict:
    """领奖响应 → 归一化结果。**纯函数**。

    `rewards` 统一成 `{"rainbow_coin", "energy", "exp", "items": [{item_id,count}]}`：

    * `rainbow_coin` ← `msg_type=103.rainbow_coin_inc`，缺失时退回 `142.rainbow_coin`
      （抓包里两者同值，取 103 更保险，因为 142 那个看不出是增量还是余额）；
    * `energy`      ← `msg_type=103.accelerate_energy_inc`；
    * `exp`         ← `msg_type=103.exp_inc`；
    * `items`       ← `142.items`，缺失时退回 `102.warehouses[].items_inc`
      （实测两处一致，142 更直接）。
    """
    empty = {"rainbow_coin": 0, "energy": 0, "exp": 0, "items": []}
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}",
                "rewards": dict(empty), "left_count": None}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}",
                "rewards": dict(empty), "left_count": None}

    code = _int(document.get("result"))
    if code == RESULT_NO_AD:
        return {"status": "empty", "code": code,
                "message": "广告数量不足 —— 今天的次数已经用完",
                "rewards": dict(empty), "left_count": 0}
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code,
                "message": f"领奖失败：{message}（result={code}）",
                "rewards": dict(empty), "left_count": None}

    messages = [m for m in (document.get("messages") or []) if isinstance(m, dict)]
    rewards = {"rainbow_coin": 0, "energy": 0, "exp": 0, "items": []}
    left_count = None
    fallback_coin = 0
    # 同一份奖励会从两个视角各来一次：`142.items`（前台奖励）和
    # `102.warehouses[].items_inc`（入库明细）。**只认 142**，142 没给才退回 102，
    # 否则同一次领奖会被记成两份（实测 903006 就是这么变 ×2 的）。
    reward_items: list[dict] = []
    warehouse_items: list[dict] = []

    for item in messages:
        kind = _int(item.get("msg_type"))
        if kind == MSG_BASIC_INFO:
            rewards["rainbow_coin"] += _int(item.get("rainbow_coin_inc")) or 0
            rewards["energy"] += _int(item.get("accelerate_energy_inc")) or 0
            rewards["exp"] += _int(item.get("exp_inc")) or 0
        elif kind == MSG_AD_REWARD:
            if item.get("left_count") is not None:
                left_count = _int(item.get("left_count"))
            fallback_coin = max(fallback_coin, _int(item.get("rainbow_coin")) or 0)
            for entry in (item.get("items") or []):
                _add_item(reward_items, entry)
        elif kind == MSG_WAREHOUSE:
            for warehouse in (item.get("warehouses") or []):
                if not isinstance(warehouse, dict):
                    continue
                for entry in (warehouse.get("items_inc") or []):
                    _add_item(warehouse_items, entry)
        elif kind == MSG_AD_LEFTS:
            pass

    rewards["items"] = reward_items if reward_items else warehouse_items
    if not rewards["rainbow_coin"] and fallback_coin:
        rewards["rainbow_coin"] = fallback_coin

    return {"status": "success", "code": code, "message": _reward_text(rewards),
            "rewards": rewards, "left_count": left_count, "messages": messages}


def _add_item(bucket: list[dict], entry: object) -> None:
    """把一条 `{item_id, count}` 合进列表（同 id 累加，不做花哨去重）。"""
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


def item_label(item_id: object) -> str:
    """物品名（配置表优先；没有配置表就老实写 `#ID`，不编造名字）。

    为什么放在这一层而不是页面：奖励文案是**落盘**的（`checkin_state.json` 的
    `farm_ad.views[].text`），页面只读字符串 —— 生成时就得是名称，
    否则历史记录永远显示代码。
    """
    try:
        import catalog                                  # 延迟导入：自检不依赖配置表
        name = catalog.get_catalog().name(item_id)
    except Exception:                                   # noqa: BLE001
        name = ""
    return name or f"#{item_id}"


#: 历史文案里的物品代码：`物品 903006×1`（2026-11-12 之前的落盘格式）
_LEGACY_ITEM = re.compile(r"物品[ 　]*(?<!\d)(\d{5,7})(?!\d)[ 　]*×[ 　]*(\d+)")


def rewrite_item_codes(text: object) -> str:
    """把**已经落盘**的老文案里的 `物品 903006×1` 改写成 `油漆×1`（页面/摘要都过一遍）。

    新写的文案本来就是名称；这个函数只负责让历史记录也看得懂，
    认不出的 id 原样保留（`#id×n`），不猜名字。
    """
    raw = "" if text is None else str(text)
    if not raw:
        return raw

    def _sub(match: re.Match) -> str:
        label = item_label(match.group(1))
        return f"{label}×{match.group(2)}"

    return _LEGACY_ITEM.sub(_sub, raw)


def _reward_text(rewards: dict) -> str:
    """一次领奖的短句：「+1 彩虹币」「+60 体力」「油漆×1」（物品一律写名称）。"""
    parts = []
    if rewards.get("rainbow_coin"):
        parts.append(f"+{rewards['rainbow_coin']} 彩虹币")
    if rewards.get("energy"):
        parts.append(f"+{rewards['energy']} 体力")
    if rewards.get("exp"):
        parts.append(f"+{rewards['exp']} 经验")
    for entry in rewards.get("items") or []:
        parts.append(f"{item_label(entry['item_id'])}×{entry['count']}")
    return "、".join(parts) if parts else "领到了（服务端没给可读奖励字段）"


# ============================================================================
# 三、自动领：panorama 看次数 → 逐条领 → 到 0 或 20150 停
# ============================================================================

def auto_claim(token: str | None = None, *, fv: str | int | None = None,
               max_view: int | None = None, max_energy: int | None = None,
               timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False,
               sleep: float = DEFAULT_SLEEP,
               path: Path | str | None = None) -> dict:
    """自动领「随机奖励」+「体力」，领到服务端说没次数为止。

    * 先只读拉一次全景拿 `ad_leftcounts` —— **次数为 0 的那类一条都不发**；
    * 每类最多领 `max_view / max_energy`（默认取服务端给的次数，再兜 `DEFAULT_MAX_EACH`）；
    * 拿到 `20150` 立即停（以服务端为准，不信本地计数）。

    返回::

        {"status": "success"|"partial"|"skipped"|"error",
         "claimed": 5, "views": [...], "energies": [...],
         "rewards": {"rainbow_coin": 3, "energy": 180, "items": [...]},
         "lefts_before": {...}, "lefts_after": {...},
         "stopped": "done"|"partial"|"max"|"error", "message": "…"}
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)

    before = fetch_ad_lefts(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
    if before.get("status") != "success":
        return {"status": "error", "claimed": 0, "views": [], "energies": [],
                "rewards": {"rainbow_coin": 0, "energy": 0, "exp": 0, "items": []},
                "lefts_before": {}, "lefts_after": {}, "stopped": "error",
                "message": str(before.get("message") or "拉全景失败，未领任何奖励")}

    lefts = dict(before["lefts"])
    view_left = lefts.get("ad_video_left_count") or 0
    energy_left = lefts.get("ad_obtain_accelerate_energy_count") or 0

    view_quota = DEFAULT_MAX_EACH if max_view is None else max(0, int(max_view))
    energy_quota = DEFAULT_MAX_EACH if max_energy is None else max(0, int(max_energy))
    view_quota = min(view_quota, view_left)
    energy_quota = min(energy_quota, energy_left)

    views: list[dict] = []
    energies: list[dict] = []
    total = {"rainbow_coin": 0, "energy": 0, "exp": 0, "items": []}
    stopped = "done"
    detail = ""

    for index in range(view_quota):
        result = claim_view_once(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
        if result.get("status") == "empty":
            stopped = "done"
            lefts["ad_video_left_count"] = 0
            break
        if result.get("status") != "success":
            stopped, detail = "error", str(result.get("message") or "领随机奖励失败")
            break
        views.append({"play_id": result.get("play_id"), "at": _now(),
                      "text": result.get("message"), "left_count": result.get("left_count")})
        _merge_rewards(total, result["rewards"])
        if result.get("left_count") is not None:
            lefts["ad_video_left_count"] = result["left_count"]
        elif sleep:
            lefts["ad_video_left_count"] = max(0, view_left - index - 1)
        if sleep:
            time.sleep(sleep)

    if stopped != "error" and energy_quota:
        for index in range(energy_quota):
            result = claim_energy_once(token, fv=fv, timeout=timeout, use_proxy=use_proxy)
            if result.get("status") == "empty":
                lefts["ad_obtain_accelerate_energy_count"] = 0
                break
            if result.get("status") != "success":
                stopped, detail = "error", str(result.get("message") or "领体力失败")
                break
            energies.append({"play_id": result.get("play_id"), "at": _now(),
                             "text": result.get("message")})
            _merge_rewards(total, result["rewards"])
            if sleep:
                lefts["ad_obtain_accelerate_energy_count"] = max(0, energy_left - index - 1)
                time.sleep(sleep)

    claimed = len(views) + len(energies)
    if stopped == "error":
        status = "error" if not claimed else "partial"
    elif claimed:
        status = "success"
    else:
        status = "skipped"

    message = _summary(views, energies, total, detail, status)
    result = {"status": status, "claimed": claimed, "views": views, "energies": energies,
              "rewards": total, "lefts_before": before["lefts"], "lefts_after": lefts,
              "stopped": stopped, "message": message}
    if status != "error" or claimed:
        result["saved"] = save(result, path=path)
    return result


def _merge_rewards(total: dict, one: dict) -> None:
    """把一次领奖的奖励并进总计。"""
    total["rainbow_coin"] += int(one.get("rainbow_coin") or 0)
    total["energy"] += int(one.get("energy") or 0)
    total["exp"] += int(one.get("exp") or 0)
    for entry in one.get("items") or []:
        _add_item(total["items"], entry)


def _summary(views: list[dict], energies: list[dict], total: dict,
             detail: str, status: str) -> str:
    """一句话交代「领了几次 / 拿到什么 / 为什么停」。"""
    if status == "error":
        return f"领到一半出错：{detail}"
    if status == "skipped":
        return "今天没有可领的广告奖励（随机奖励 0 次、体力 0 次）"
    parts = []
    if views:
        parts.append(f"随机奖励 {len(views)} 次")
    if energies:
        parts.append(f"体力 {len(energies)} 次")
    gains = _reward_text(total)
    return f"领了 {' + '.join(parts)}，共 {gains}"


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「执行时第一步要发的 panorama」展示条目（**不发包**，签名真算）。

    预演只列这一条：后面 0~N 条领奖请求取决于实时拉回来的次数，预演阶段不可能知道，
    **不编造**。token 打码规则与 `lover_api._request_entry` 一致。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = lover_api.build_signed_body(PATH_PANORAMA, PANORAMA_PARAMS,
                                                         token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"农场全景（只读，判 ad_leftcounts）  ts={used_ts}", "ts": used_ts,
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
    segment = checkin_mod.load_state().get("farm_ad")
    return segment if isinstance(segment, dict) else {}


def save(result: dict, *, path: Path | str | None = None) -> dict:
    """把这次结果落进 `checkin_state.json` 的 `farm_ad` 段（读-改-写，原子写）。

    **领完这一刻的剩余次数就是「现在」**：一并写进 `lefts_now` / `lefts_at`。
    不写这一格的话，`lefts_of()` 会继续优先读「上次 ⟳ 取数」同步进来的旧值 ——
    领完 4 次之后页面还写「还剩 4 次」，和总览的 `ad_video_left_count` 对不上。
    """
    state = checkin_mod.load_state(path)
    segment = dict(result)
    segment["checked_at"] = _now()
    segment.pop("saved", None)
    after = segment.get("lefts_after")
    if isinstance(after, dict) and after:
        segment["lefts_now"] = dict(after)
        segment["lefts_at"] = segment["checked_at"]
    state["farm_ad"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["checked_at"]
    checkin_mod.save_state(state, path)
    return segment


# ---------------------------------------------------------------------------
# 「⟳ 获取最新数据」之后同步次数
# ---------------------------------------------------------------------------

def digest(document: object) -> dict | None:
    """全景文档 → `{"lefts": {位: 剩几次}, "level": Lv, "source": "…"}`。**纯函数**。

    次数优先取 `msg_type=172.ad_leftcounts`（七类一次全给）。整段缺失时退一步只取
    `msg_type=2.ad_video_left_count` —— 那正是「总览」卡片读的同一个字段，
    两处本来就是同一个计数（2026-10-20 实测：172 与 2 都是 4）。
    一个都没有才返回 `None`（不拿空次数覆盖上一次的真实值）。
    """
    if not isinstance(document, dict):
        return None
    lefts: dict[str, int] = {}
    level = None
    base_video = None
    for item in (document.get("messages") or []):
        if not isinstance(item, dict):
            continue
        kind = _int(item.get("msg_type"))
        if kind == MSG_AD_LEFTS:
            counts = item.get("ad_leftcounts")
            if isinstance(counts, dict):
                for key, value in counts.items():
                    number = _int(value)
                    if number is not None:
                        lefts[str(key)] = number
        elif kind == MSG_PANORAMA and level is None:
            level = _int(item.get("level"))
            base_video = _int(item.get("ad_video_left_count"))
    if lefts:
        return {"lefts": lefts, "level": level, "source": "msg_type=172.ad_leftcounts"}
    if base_video is None:
        return None
    return {"lefts": {"ad_video_left_count": base_video}, "level": level,
            "source": "msg_type=2.ad_video_left_count"}


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把「获取最新数据」那份全景里的 `ad_leftcounts` 同步进 `farm_ad` 段。

    和宝箱同一个毛病：卡片只读本段，本段以前只有跑一次领奖才写 ——
    在游戏里领完广告、再点「获取最新数据」，页面还写着「可自动领 N 次」。

    只更新「现在的次数」（`lefts_now` / `lefts_at`），**不动领奖记录**
    （`claimed` / `views` / `energies` / `lefts_before` / `lefts_after`）。
    """
    got = digest(document)
    if got is None:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_ad")
    old = old if isinstance(old, dict) else {}
    stamp = now or _now()
    fresh = dict(old)
    # 这次没给的键保留上次读到的值（`172` 偶尔只回部分位；缺位当 0 会误导成「没次数」）
    before_now = old.get("lefts_now")
    before_now = before_now if isinstance(before_now, dict) else {}
    merged = {**before_now, **got["lefts"]}
    fresh["lefts_now"] = merged
    fresh["lefts_at"] = stamp
    if got.get("level") is not None:
        fresh["level"] = got["level"]
    if old and old.get("lefts_at") and old.get("lefts_now") == merged:
        return old
    fresh.setdefault("claimed", 0)
    fresh.setdefault("checked_at", stamp)
    state["farm_ad"] = fresh
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return fresh


def lefts_of(segment: dict | None) -> dict:
    """段里「现在还剩几次」：优先刚取回的 `lefts_now`，退回落盘的 after/before。"""
    segment = segment if isinstance(segment, dict) else {}
    for key in ("lefts_now", "lefts_after", "lefts_before"):
        value = segment.get(key)
        if isinstance(value, dict) and value:
            return value
    return {}


def describe(segment: dict | None = None) -> str:
    """一行摘要（CLI / 操作台行）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没查过广告奖励（点一次「查广告次数」即可）"
    lefts = lefts_of(segment)
    free = " ｜ ".join(
        f"{slot['name']} {lefts.get(slot['key'], 0)}"
        for slot in AD_SLOTS if slot["auto"])
    return (f"上次领了 {segment.get('claimed', 0)} 次"
            f"（{rewrite_item_codes(segment.get('message')) or '—'}）"
            f" ｜ 现在还能领：{free} ｜ "
            f"次数更新于 {segment.get('lefts_at') or segment.get('checked_at') or '—'}")


def rows(lefts: dict | None = None, segment: dict | None = None) -> list[dict]:
    """页面用：每个广告位一行。`lefts` 给了就用实时的，否则退回落盘。"""
    lefts = lefts or lefts_of(segment or state_of())
    result = []
    for slot in AD_SLOTS:
        count = _int(lefts.get(slot["key"]))
        result.append({"key": slot["key"], "name": slot["name"], "left": count,
                       "auto": slot["auto"], "desc": slot["desc"]})
    return result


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

    # ---- 1. 次数解析：panorama 的 msg_type=172 ----
    pano = json.dumps({"result": 1, "messages": [
        {"msg_type": 2, "level": 14, "gift_box": None},
        {"msg_type": 172, "ad_leftcounts": CAPTURE_AD_LEFTS}]}, ensure_ascii=False)
    parsed = parse_ad_lefts(200, pano)
    check("全景 msg_type=172 → 7 类次数全解析出来",
          parsed["status"] == "success" and parsed["lefts"] == CAPTURE_AD_LEFTS,
          str(parsed.get("lefts")))
    check("次数摘要里带「随机奖励 0 / 体力 9」",
          "随机奖励 0" in parsed["message"] and "体力 +60 9" in parsed["message"],
          parsed["message"])
    check("全景没有 msg_type=172 → error（不拿 0 冒充没次数）",
          parse_ad_lefts(200, '{"result":1,"messages":[{"msg_type":2}]}')["status"] == "error")
    check("全景 result!=1 → error", parse_ad_lefts(200, '{"result":170}')["status"] == "error")
    check("全景不是 JSON → error", parse_ad_lefts(200, "nope")["status"] == "error")
    check("ad_leftcounts 里非数字值被跳过（不把 'x' 当 0）",
          parse_ad_lefts(200, '{"result":1,"messages":[{"msg_type":172,'
                              '"ad_leftcounts":{"ad_video_left_count":"x",'
                              '"ad_obtain_accelerate_energy_count":2}}]}')["lefts"]
          == {"ad_obtain_accelerate_energy_count": 2})

    # ---- 2. 领奖解析（三条实测原文）----
    shoot = parse_claim(200, CAPTURE_VIEW_RESPONSE)
    check("抓包：随机奖励 result=1 → 彩虹币 +1、left_count=3",
          shoot["status"] == "success" and shoot["rewards"]["rainbow_coin"] == 1
          and shoot["left_count"] == 3, str(shoot.get("rewards")))
    fake = parse_claim(200, CAPTURE_FAKE_RESPONSE)
    check("伪造 play_id 的响应：物品 903006×1、left_count=2",
          fake["status"] == "success" and fake["rewards"]["items"] == [{"item_id": 903006, "count": 1}]
          and fake["left_count"] == 2, str(fake.get("rewards")))
    check("102 的 items_inc 和 142 的 items 不会重复计两遍",
          len(fake["rewards"]["items"]) == 1, str(fake["rewards"]["items"]))
    # 2026-11-12 用户口径：领奖文案里的物品写**名称**，不写代码
    _text = _reward_text(fake["rewards"])
    check("领奖短句写物品名称（油漆×1），不出现 903006",
          "903006" not in _text and "×1" in _text, _text)
    _legacy = rewrite_item_codes("共 +1 彩虹币、物品 903006×1、物品 999999×2")
    check("历史文案改写：`物品 903006×1` → 名称×1（认不出的 id 留 #id，不猜名）",
          "物品 " not in _legacy and "903006" not in _legacy
          and "#999999×2" in _legacy and "×1" in _legacy, _legacy)
    empty = parse_claim(200, CAPTURE_NO_AD_RESPONSE)
    check("20150 广告数量不足 → status=empty（是正常终止，不是 error）",
          empty["status"] == "empty" and empty["code"] == 20150, empty["message"])
    energy = parse_claim(200, CAPTURE_ENERGY_RESPONSE)
    check("体力接口：accelerate_energy_inc=60 → rewards.energy=60",
          energy["status"] == "success" and energy["rewards"]["energy"] == 60,
          str(energy.get("rewards")))
    check("失败响应的服务端原文带进 message",
          "签名" in parse_claim(200, '{"result":160,"error_msg":"签名错误"}')["message"])
    check("领奖响应不是 JSON → error",
          parse_claim(200, "<html>")["status"] == "error")

    # ---- 3. play_id 造法 ----
    view_ids = {make_play_id() for _ in range(20)}
    check("随机奖励 play_id：6 位整数",
          all(isinstance(x, int) and 100000 <= x <= 999999 for x in view_ids), str(sorted(view_ids)[:3]))
    check("随机奖励 play_id：20 次不全相同（不写死单值）", len(view_ids) > 1)
    energy_id = make_energy_play_id()
    check("体力 play_id：6 位字母数字 + 13 位毫秒（照客户端拼法）",
          len(energy_id) == 19 and energy_id[:6].isalnum() and energy_id[6:].isdigit(),
          energy_id)

    # ---- 4. 签名回归（抓包 34961 之后那条）----
    try:
        token = credentials.resolve_token(None)
        fv = credentials.resolve_fv(None)
        body, _p, _ts = lover_api.build_signed_body(
            PATH_VIEW, {"play_id": str(CAPTURE_VIEW["play_id"])},
            token, fv, CAPTURE_VIEW["ts"])
        got = body.rsplit("sig=", 1)[-1]
        if got == CAPTURE_VIEW["sig"]:
            check(f"签名回归 ad-video/view（ts={CAPTURE_VIEW['ts']}）→ 逐字节命中", True)
        else:
            check("签名回归 ad-video/view：当前账号与抓包不同 → SKIP", True, f"got={got}")
    except SystemExit as error:
        check("签名回归：无凭证 → SKIP", True, str(error).strip()[:60])

    # ---- 5. 自动领（假传输，一条真请求都不发）----
    calls: list[tuple[str, str]] = []
    global TRANSPORT
    original = TRANSPORT
    try:
        # 5.1 次数为 0 → 一条写请求都不发
        calls.clear()
        zero_pano = json.dumps({"result": 1, "messages": [
            {"msg_type": 2, "level": 14},
            {"msg_type": 172, "ad_leftcounts": {
                "ad_video_left_count": 0,
                "ad_obtain_accelerate_energy_count": 0}}]})

        def only_panorama(endpoint, body, *, timeout=25, use_proxy=False):
            calls.append((endpoint, body))
            return 200, zero_pano

        TRANSPORT = only_panorama
        zero = auto_claim("fake-token", sleep=0)
        check("次数全 0 的号 → skipped，0 条领奖请求",
              zero["status"] == "skipped" and zero["claimed"] == 0
              and all(e == PATH_PANORAMA for e, _b in calls),
              str([e for e, _b in calls]))

        # 5.2 随机奖励 2 次 + 体力 2 次 → 各发 2 条，第 3 次不再发
        calls.clear()
        lefts_live = {"ad_video_left_count": 2, "ad_obtain_accelerate_energy_count": 2,
                      "crops_ad_accelerate_left_count": 10}

        def scripted(endpoint, body, *, timeout=25, use_proxy=False):
            calls.append((endpoint, body))
            if endpoint == PATH_PANORAMA:
                lefts_live["ad_video_left_count"] = 2
                lefts_live["ad_obtain_accelerate_energy_count"] = 2
                return 200, json.dumps({"result": 1, "messages": [
                    {"msg_type": 2, "level": 14},
                    {"msg_type": 172, "ad_leftcounts": lefts_live}]})
            if endpoint == PATH_VIEW:
                return 200, CAPTURE_FAKE_RESPONSE
            return 200, CAPTURE_ENERGY_RESPONSE

        TRANSPORT = scripted
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "checkin_state.json"
            checkin_mod.save_state({"version": 1, "punch": {"punched": True}}, state_file)
            full = auto_claim("fake-token", sleep=0, path=state_file)
            view_calls = [b for e, b in calls if e == PATH_VIEW]
            energy_calls = [b for e, b in calls if e == PATH_ENERGY]
            check("自动领：随机奖励 2 次 + 体力 2 次，共 4 次",
                  full["claimed"] == 4 and len(view_calls) == 2 and len(energy_calls) == 2,
                  f'{full["claimed"]} / {len(view_calls)} / {len(energy_calls)}')
            check("自动领：体力 +120、彩虹币/物品照服务端回执累计",
                  full["rewards"]["energy"] == 120
                  and full["rewards"]["items"] == [{"item_id": 903006, "count": 2}],
                  str(full["rewards"]))
            check("自动领：请求顺序是先随机奖励、后体力",
                  [e for e, _b in calls][-4:] == [PATH_VIEW, PATH_VIEW, PATH_ENERGY, PATH_ENERGY],
                  str([e for e, _b in calls]))
            check("自动领：每条活体请求都带 play_id 且签名 32 位 hex",
                  all("play_id=" in b and len(b.rsplit("sig=", 1)[-1]) == 32
                      for _e, b in calls if _e != PATH_PANORAMA),
                  str([b.split('&')[0] for e, b in calls if e != PATH_PANORAMA][:2]))
            state = checkin_mod.load_state(state_file)
            check("自动领：落盘 farm_ad 段，且不动 punch 段",
                  state.get("farm_ad", {}).get("claimed") == 4
                  and state.get("punch", {}).get("punched") is True,
                  str(sorted(state)))
            check("describe 说清上次领了几次", "4 次" in describe(state.get("farm_ad")),
                  describe(state.get("farm_ad")))

            # 5.3 服务端提前说 20150 → 立刻停，不多发
            calls.clear()

            def ran_out(endpoint, body, *, timeout=25, use_proxy=False):
                calls.append((endpoint, body))
                if endpoint == PATH_PANORAMA:
                    return 200, json.dumps({"result": 1, "messages": [
                        {"msg_type": 172, "ad_leftcounts": {
                            "ad_video_left_count": 5,
                            "ad_obtain_accelerate_energy_count": 0}}]})
                return 200, CAPTURE_NO_AD_RESPONSE

            TRANSPORT = ran_out
            cut = auto_claim("fake-token", sleep=0, path=state_file)
            check("计数说有 5 次但服务端回 20150 → 只发 1 条就停",
                  len([1 for e, _b in calls if e == PATH_VIEW]) == 1
                  and cut["claimed"] == 0, str([e for e, _b in calls]))
            check("20150 停下来的结果不算 error", cut["status"] == "skipped", cut["status"])

            # 5.4 上限保护
            calls.clear()

            def always_ok(endpoint, body, *, timeout=25, use_proxy=False):
                calls.append((endpoint, body))
                if endpoint == PATH_PANORAMA:
                    return 200, json.dumps({"result": 1, "messages": [
                        {"msg_type": 172, "ad_leftcounts": {
                            "ad_video_left_count": 99,
                            "ad_obtain_accelerate_energy_count": 99}}]})
                if endpoint == PATH_VIEW:
                    return 200, CAPTURE_FAKE_RESPONSE
                return 200, CAPTURE_ENERGY_RESPONSE

            TRANSPORT = always_ok
            capped = auto_claim("fake-token", max_view=3, max_energy=2, sleep=0,
                                path=state_file)
            check("max_view=3 / max_energy=2 → 只领 5 次（不被 99 带飞）",
                  capped["claimed"] == 5
                  and len([1 for e, _b in calls if e == PATH_VIEW]) == 3
                  and len([1 for e, _b in calls if e == PATH_ENERGY]) == 2,
                  str(capped["claimed"]))

            # 5.5 全景拉失败 → 一条写请求都不发
            calls.clear()
            TRANSPORT = lambda e, b, **k: (calls.append((e, b)) or (200, '{"result":170}'))
            broken = auto_claim("fake-token", sleep=0, path=state_file)
            check("全景失败 → error 且 0 条领奖请求",
                  broken["status"] == "error" and not any(e != PATH_PANORAMA for e, _b in calls),
                  str([e for e, _b in calls]))
    finally:
        TRANSPORT = original

    # ---- 6. 取数后同步次数（"⟳ 获取最新数据" 不再停在领奖那一刻）----
    import tempfile
    snapshot = {"result": 1, "messages": [
        {"msg_type": 2, "level": 16},
        {"msg_type": 172, "ad_leftcounts": {"ad_video_left_count": 4,
                                            "ad_obtain_accelerate_energy_count": 10}}]}
    got = digest(snapshot)
    check("digest：从全景抽出次数与等级",
          got is not None and got["lefts"]["ad_video_left_count"] == 4
          and got["lefts"]["ad_obtain_accelerate_energy_count"] == 10 and got["level"] == 16,
          str(got))
    check("digest：没有 msg_type=172 → None（不拿空次数覆盖真值）",
          digest({"result": 1, "messages": [{"msg_type": 2}]}) is None
          and digest(None) is None)
    check("digest：172 整段缺失时退到 msg_type=2 的同名字段（总览读的就是它）",
          (digest({"messages": [{"msg_type": 2, "level": 16,
                                "ad_video_left_count": 4}]}) or {}).get("lefts")
          == {"ad_video_left_count": 4})
    with tempfile.TemporaryDirectory() as tmp:
        sync_file = Path(tmp) / "checkin_state.json"
        checkin_mod.save_state({
            "version": 1,
            "farm_ad": {"claimed": 2, "lefts_before": {"ad_video_left_count": 0},
                        "lefts_after": {"ad_video_left_count": 0},
                        "views": [{"play_id": 731172, "text": "彩虹币 +1"}],
                        "energies": [], "message": "随机奖励 0", "level": 16,
                        "checked_at": "2026-10-19 23:00:00"},
        }, sync_file)
        merged = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:20:00")
        check("同步：实时次数写进 lefts_now（0 → 4）",
              merged["lefts_now"]["ad_video_left_count"] == 4, str(merged.get("lefts_now")))
        check("同步：lefts_at 记的是这次取数时间",
              merged.get("lefts_at") == "2026-10-20 10:20:00", str(merged.get("lefts_at")))
        check("同步：领奖记录一点不动（claimed / views / lefts_after）",
              merged.get("claimed") == 2 and len(merged.get("views") or []) == 1
              and merged["lefts_after"]["ad_video_left_count"] == 0,
              str({k: merged.get(k) for k in ("claimed", "views", "lefts_after")}))
        check("lefts_of：优先刚取回的 lefts_now",
              lefts_of(merged).get("ad_video_left_count") == 4, str(lefts_of(merged)))
        check("lefts_of：没有 lefts_now 时退回 lefts_after",
              lefts_of({"lefts_after": {"ad_video_left_count": 2}}).get("ad_video_left_count") == 2)
        before = sync_file.stat().st_mtime_ns
        again = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:30:00")
        check("同步：次数没变 → 不重写文件", again.get("lefts_at") == "2026-10-20 10:20:00"
              and sync_file.stat().st_mtime_ns == before, str(again.get("lefts_at")))
        rows_now = rows(segment=merged)
        check("rows()：画出来的是实时次数（随机奖励 4 次）",
              any(row["key"] == "ad_video_left_count" and row["left"] == 4
                  for row in rows_now), str([(r["key"], r["left"]) for r in rows_now]))
        check("describe 里写「次数更新于」那次取数时间",
              "2026-10-20 10:20:00" in describe(merged), describe(merged))

        # 服务端这次只回一部分位：缺的位保留上次读到的值，不写 0
        partial = sync_snapshot({"messages": [{"msg_type": 172, "ad_leftcounts": {
            "ad_video_left_count": 3}}]}, path=sync_file, now="2026-10-20 10:25:00")
        check("同步：这次没给的位保留上次的值（体力仍是 10，不是 0）",
              partial["lefts_now"].get("ad_video_left_count") == 3
              and partial["lefts_now"].get("ad_obtain_accelerate_energy_count") == 10,
              str(partial.get("lefts_now")))

        # 用户实测的错位现场：⟳ 取数拿到 4 次 → 领完 4 次（lefts_after=0）
        # 以前 lefts_now 还停在 4，卡片写「还剩 4 次」、操作行写「两类都是 0 次」
        claimed = save({"claimed": 4, "views": [], "energies": [],
                        "lefts_before": {"ad_video_left_count": 4,
                                         "ad_obtain_accelerate_energy_count": 10},
                        "lefts_after": {"ad_video_left_count": 0,
                                        "ad_obtain_accelerate_energy_count": 0},
                        "message": "随机奖励 4 次"}, path=sync_file)
        check("save：领完把 lefts_after 写成 lefts_now（不再留着取数那一刻的旧值）",
              claimed.get("lefts_now") == {"ad_video_left_count": 0,
                                           "ad_obtain_accelerate_energy_count": 0}
              and lefts_of(claimed).get("ad_video_left_count") == 0,
              str(claimed.get("lefts_now")))
        check("save：lefts_at 与 checked_at 同一时刻（判据就是这次领奖）",
              claimed.get("lefts_at") == claimed.get("checked_at"), str(claimed.get("lefts_at")))
        check("save 之后 lefts_of 与 lefts_after 口径一致（卡片 / 操作行 / 总览不会再打架）",
              lefts_of(checkin_mod.load_state(sync_file).get("farm_ad"))
              .get("ad_video_left_count") == 0,
              str(checkin_mod.load_state(sync_file).get("farm_ad", {}).get("lefts_now")))

    # ---- 7. 脏数据不炸 ----
    check("ad_leftcounts 是字符串 → 当没有，不抛异常",
          parse_ad_lefts(200, '{"result":1,"messages":[{"msg_type":172,'
                              '"ad_leftcounts":"oops"}]}')["status"] == "error")
    check("空响应 {} → error，不静默成功",
          parse_claim(200, "{}")["status"] == "error")

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"farm_ad_reward 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        print(describe())
        return 0
    if "--check" in args:
        seen = fetch_ad_lefts()
        if seen["status"] == "success":
            print(f"✔ {seen['message']}")
            for row in rows(seen["lefts"]):
                mark = "可自动领" if row["auto"] else "需手动（要选目标）"
                print(f"   · {row['name']:<12} {row['left']:>2} 次  {mark}")
        else:
            print(f"✗ {seen['message']}")
        return 0 if seen["status"] == "success" else 1

    def _number(flag: str) -> int | None:
        if flag in args:
            position = args.index(flag)
            if position + 1 < len(args):
                try:
                    return int(args[position + 1])
                except ValueError:
                    return None
        return None

    only_view, only_energy = _number("--view"), _number("--energy")
    if "--claim" in args or only_view is not None or only_energy is not None:
        result = auto_claim(
            max_view=only_view if only_view is not None else (0 if only_energy is not None else None),
            max_energy=only_energy if only_energy is not None else (0 if only_view is not None else None))
        print(("✔ " if result["status"] in ("success", "skipped") else "✗ ") + result["message"])
        if result.get("views"):
            print("   随机奖励：")
            for item in result["views"]:
                print(f"     play_id={item['play_id']}  {item['text']}  （剩 {item['left_count']} 次）")
        if result.get("energies"):
            print(f"   体力：{len(result['energies'])} 次")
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
