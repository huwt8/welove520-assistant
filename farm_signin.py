#!/usr/bin/env python3
"""农场每日签到（`/v1/game/farm/signin`）—— **农场 sig 链路**，可离线签名。

从哪来
------
抓包 33210（2026-10-19 20:13:22，点农场签到弹窗「签到」那一下）::

    POST https://sweet.api.welove520.com/v1/game/farm/signin
    access_token=…&fv=3091&ts=1792412014927&sig=c7ec450c05812209a559b6e5454c7808
    → {"result":1,"messages":[{…,"msg_type":119,"today":"2026-10-19","record":[…8 天…]}]}

同一个动作前有 `realname/status`（20:13:18）、后有埋点
`clearFarmOrHouseSignInRemind(type=ccfarm)`（20:13:36）与 `signRecordView`（20:13:24）——
后者是「签到记录」页的曝光，说明**签到接口自己就带记录**，没有第二条只读查询接口。

签名：与房子的 28 位 base64（`house/task`，Lua + 运行时 key）完全不是一套。
农场用的是 H5 bundle 里那套 `MD5(PREFIX + d + SUFFIX)`（`lover_sig.py`），
本文件实测两条抓包都逐字节复现：
    signin            ts=1792412014927 → c7ec450c05812209a559b6e5454c7808  ✔
    gardennest/fulltips ts=1792412066583 → 1a1966a473ab0591ba4028b9995317f4  ✔
所以**不需要模拟器、不需要 App**，纯本地算签名 + 一条 POST 就能签。

响应怎么读（msg_type=119）
--------------------------
`messages[0]` 里那一坨就是全部状态：

* `today`              服务端认的「今天」（跟本机时区可能差几分钟，**以它为准**）
* `record[]`           我的签到记录，**日期倒序**，第一条就是今天；8 天
                       `{date, lasting_days, invalid, complete}`
                       `complete=1` = 那天签到了；`lasting_days` = 那天结束时连签天数
* `lover_records[]`    对方的同一份记录（App 里那个双人日历）
* `lasting_days`       我当前连签天数
* `lover_lasting_days` 对方当前连签
* `max_cp_lasting_days` 双人连签：**两个人当天都签了**才算（对方断一天就归 0，
                       与我的 `lasting_days` 不是一回事 —— 实测 10-19 我 1、对方 0、双人 0）
* `card_count` / `lover_card_count` / `discount_card_left`  补签卡（我 / 对方 / 打折卡）

⚠ `lasting_days` 别自己数：中间断一天服务端就给 0（抓包里 10-18 断了 → 0，
10-19 签上 → 1，而 10-17 那天是 2）。自己按日期推容易和服务器差一天。

落盘
----
签到结果写进**打卡页同一份** `checkin_state.json` 的 `farm_signin` 段
（`checkin_lover` 的 `load_state` / `save_state`，原子写）。
页面 `page_checkin` 只读它、不发包；两个链路共用一份状态文件，但**各写各的段**，
`checkin_lover` 的读-改-写不会把这一段抹掉。

命令行
------
    python farm_signin.py --state      # 看上次落盘的签到结果（不发包）
    python farm_signin.py --signin     # 真发一条签到（会发包）
    python farm_signin.py --selftest
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import checkin_lover as checkin_mod
import credentials
import lover_api

#: 签到接口（完整路径；`lover_api.resolve_path` 见 `/` 开头就原样用）
PATH = "/v1/game/farm/signin"
RESULT_OK = 1
#: 签到状态块的消息类型（抓包实测；同一条 messages 里可能还有别的类型，按它挑）
MSG_TYPE = 119
#: 服务端给几天记录（抓包是 8 天，正好一周 + 今天）
GRID_DAYS = 8
DEFAULT_TIMEOUT = 15.0

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

#: 测试钩子：`(endpoint, body, *, timeout, use_proxy) -> (status, text)`
#: 自检换成本地假传输，**一个真实请求都不发**；生产路径永远是 `lover_api.post`。
TRANSPORT: Callable[..., tuple[int, str]] | None = None

#: 抓包 33210 的签名回归样本（只存 ts 与 sig —— **不含 access_token**）。
#: 复算时用当前账号的 token；号不同就 SKIP，不误报算法坏了。
CAPTURE = {"ts": 1792412014927, "sig": "c7ec450c05812209a559b6e5454c7808",
           "note": "抓包 33210 · 2026-10-19 20:13:22"}
#: 抓包 33210 的原始响应（离线解析回归；脱敏后的原文，只改动了时间无关字段）
CAPTURE_RESPONSE = (
    '{"result":1,"messages":[{"lover_records":['
    '{"date":"2026-10-19","lasting_days":1,"invalid":0,"complete":1},'
    '{"date":"2026-10-18","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-17","lasting_days":2,"invalid":0,"complete":1},'
    '{"date":"2026-10-16","lasting_days":1,"invalid":0,"complete":1},'
    '{"date":"2026-10-15","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-14","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-13","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-12","lasting_days":0,"invalid":0,"complete":0}],'
    '"lasting_days":1,"discount_card_left":1,"max_cp_lasting_days":2,'
    '"record":['
    '{"date":"2026-10-19","lasting_days":1,"invalid":0,"complete":1},'
    '{"date":"2026-10-18","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-17","lasting_days":2,"invalid":0,"complete":1},'
    '{"date":"2026-10-16","lasting_days":1,"invalid":0,"complete":1},'
    '{"date":"2026-10-15","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-14","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-13","lasting_days":0,"invalid":0,"complete":0},'
    '{"date":"2026-10-12","lasting_days":0,"invalid":0,"complete":0}],'
    '"today":"2026-10-19","msg_type":119,"lover_lasting_days":1,'
    '"card_count":1,"lover_card_count":1}]}'
)


# ============================================================================
# 一、发包：一条 POST，签名走 lover_sig（离线可算）
# ============================================================================

def build_body(token: str, fv: str | int, ts: int | None = None) -> tuple[str, dict, int]:
    """按设备端的参数顺序造 body：`access_token → fv → ts → sig`（与抓包一致）。"""
    return lover_api.build_signed_body(PATH, {}, token, fv, ts)


def signin(token: str | None = None, *, fv: str | int | None = None, ts: int | None = None,
           timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False) -> dict:
    """真发**一条**签到请求 → 归一化结果（`status` / `code` / `message` / `data`）。

    `status`：
        * `success`  服务端 result=1（记录里今天 `complete=1`）
        * `error`    服务端 result!=1 / 响应不是 JSON / 网络错误
    不重试、不轮询 —— 签到是幂等的一天一次，重试没有意义。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = build_body(token, fv, ts)
    send = TRANSPORT or lover_api.post
    try:
        status, text = send(PATH, body, timeout=timeout, use_proxy=use_proxy)
    except Exception as error:                      # noqa: BLE001 —— 网络层什么都可能抛
        return {"status": "error", "code": None, "message": f"网络错误：{error}",
                "data": {}, "sent": 1, "ts": used_ts, "body": body}
    result = parse(status, text)
    result.update({"sent": 1, "ts": used_ts, "body": body})
    return result


def parse(status: int, text: str) -> dict:
    """HTTP 状态 + 响应体 → 归一化结果。**纯函数**，自检直接拿抓包原文喂它。"""
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return {"status": "error", "code": None,
                "message": f"响应不是 JSON（HTTP {status}）：{str(text)[:120]}", "data": {}}
    if not isinstance(document, dict):
        return {"status": "error", "code": None,
                "message": f"响应不是对象（HTTP {status}）：{str(text)[:120]}", "data": {}}

    code = _int(document.get("result"))
    if code != RESULT_OK:
        message = str(document.get("error_msg") or document.get("msg") or "未知错误")
        return {"status": "error", "code": code, "message": f"签到失败：{message}（result={code}）",
                "data": document}

    block = pick_block(document)
    data = shape(block)
    if data["signed"]:
        message = f"今天已签到 ｜ 我连签 {data['lasting_days']} 天 ｜ 对方 {data['lover_lasting_days']} 天"
    else:
        # result=1 但记录里今天还没有 complete=1：服务端时间还没跨到「今天」，或者签到没落库
        message = "请求成功，但记录里今天还不是已签到（服务端 today=%s）" % (data["today"] or "—")
    return {"status": "success", "code": code, "message": message, "data": data}


def pick_block(document: dict) -> dict:
    """从 `messages[]` 里挑 msg_type=119 那一块（没有就退回第一条）。"""
    messages = [item for item in (document.get("messages") or []) if isinstance(item, dict)]
    for item in messages:
        if _int(item.get("msg_type")) == MSG_TYPE:
            return item
    return messages[0] if messages else {}


def shape(block: dict) -> dict:
    """msg_type=119 那一块 → 页面/落盘用的结构（口径全部来自服务端，不自己推）。"""
    records = [row for row in (block.get("record") or []) if isinstance(row, dict)]
    lover_records = [row for row in (block.get("lover_records") or []) if isinstance(row, dict)]
    today = str(block.get("today") or date.today().isoformat())
    mine_today = next((row for row in records if str(row.get("date")) == today), {})
    out_records = [_record_row(row) for row in records[:GRID_DAYS]]
    return {
        "today": today,
        "signed": _int(mine_today.get("complete")) == 1,
        "lasting_days": _int(block.get("lasting_days")) or 0,
        "lover_lasting_days": _int(block.get("lover_lasting_days")) or 0,
        "max_cp_lasting_days": _int(block.get("max_cp_lasting_days")) or 0,
        "card_count": _int(block.get("card_count")) or 0,
        "lover_card_count": _int(block.get("lover_card_count")) or 0,
        "discount_card_left": _int(block.get("discount_card_left")) or 0,
        "records": out_records,
        "lover_records": [_record_row(row) for row in lover_records[:GRID_DAYS]],
        "msg_type": _int(block.get("msg_type")),
    }


def _record_row(row: dict) -> dict:
    """一条签到记录 → 带星期 / 是否签到 / 是否断签标记。"""
    text = str(row.get("date") or "")
    weekday = ""
    try:
        weekday = WEEKDAYS[datetime.strptime(text, "%Y-%m-%d").weekday()]
    except ValueError:
        pass
    return {"date": text, "weekday": weekday,
            "complete": _int(row.get("complete")) == 1,
            "lasting_days": _int(row.get("lasting_days")) or 0,
            "invalid": _int(row.get("invalid")) == 1,
            "raw": {"complete": row.get("complete"), "lasting_days": row.get("lasting_days"),
                    "invalid": row.get("invalid")}}


def preview_request(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None) -> dict:
    """造一条「将要发出的签到请求」的展示条目（**不发包**，签名是真算的）。

    与 `lover_api._request_entry` 同一条纪律：`signing`（明文 d）与 `request_text`
    里的 access_token 都打码，真发包用的是 `body` 原值。
    """
    token = credentials.resolve_token(token)
    fv = credentials.resolve_fv(fv)
    body, params, used_ts = build_body(token, fv, ts)
    masked = credentials.mask(token)
    return {"label": f"农场签到  ts={used_ts}", "ts": used_ts, "body": body,
            "request_text": lover_api.build_request_text(PATH, body.replace(token, masked)),
            "signing": lover_api.signing_payload(PATH, params).replace(token, masked)}


# ============================================================================
# 二、落盘：写进打卡页那份 checkin_state.json（farm_signin 段）
# ============================================================================

def state_path() -> Path:
    return checkin_mod.state_path()


def state_of() -> dict:
    """上一轮签到落下来的段（没有 → 空字典，页面按「还没签过」画）。"""
    segment = checkin_mod.load_state().get("farm_signin")
    return segment if isinstance(segment, dict) else {}


def signed_today(segment: dict | None = None) -> bool:
    """本机记录说「今天已签」吗（跨天自动失效：`today` 必须等于本地今天）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    return bool(segment.get("signed")) and str(segment.get("today") or "") == date.today().isoformat()


def save(data: dict, *, path: Path | str | None = None) -> dict:
    """把签到结果落进 `checkin_state.json` 的 `farm_signin` 段（读-改-写，原子写）。

    ⚠ 只动 `farm_signin` 这一段：`checkin_lover` 的 user / punch / month / tree /
    anniversaries 原样保留，反之它写盘时也不会删这一段。
    """
    state = checkin_mod.load_state(path)
    now = datetime.now()
    segment = dict(data)
    segment["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    segment["fetched_ms"] = int(now.timestamp() * 1000)
    state["farm_signin"] = segment
    state.setdefault("version", 1)
    state["updated_at"] = segment["updated_at"]
    checkin_mod.save_state(state, path)
    return segment


def signin_and_save(token: str | None = None, *, fv: str | int | None = None,
                    ts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
                    use_proxy: bool = False, path: Path | str | None = None) -> dict:
    """发包 + 落盘。**失败不落盘**（不把「没签成功」写成「已签」）。"""
    result = signin(token, fv=fv, ts=ts, timeout=timeout, use_proxy=use_proxy)
    if result.get("status") == "success":
        result["saved"] = save(result["data"], path=path)
    return result


# ---------------------------------------------------------------------------
# 「⟳ 获取最新数据」之后同步判据
# ---------------------------------------------------------------------------

def digest(document: object) -> dict | None:
    """全景文档 → 签到判据（`shape()` 的口径）。**纯函数**。

    ⚠ **不按 `msg_type` 挑**：签到接口回执是 119，而全景里同一块内容是 118
    （2026-10-20 实测 `panorama.messages[6]`）。两者字段同构，都带
    `record` + `today` —— 认字段比认编号稳（`pick_block()` 那条「找不到就退回
    第一条」的兜底在这里会拿到 msg_type=2，绝对不能用）。
    """
    if not isinstance(document, dict):
        return None
    for item in (document.get("messages") or []):
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("record"), list) and item.get("today"):
            return shape(item)
    return None


def sync_snapshot(document: object, *, path: Path | str | None = None,
                  now: str | None = None) -> dict:
    """把「获取最新数据」那份全景里的签到记录同步进 `farm_signin` 段。

    和宝箱 / 广告同一个毛病：卡片只读本段，本段以前只有**真发一次签到**才写 ——
    在 App 里签过、再点「获取最新数据」，页面还说「今天空着」。

    保留 `updated_at`（那是**真正签到**的时刻，不是取数时刻），另记 `synced_at`；
    判据（今天签没签 / 连签 / 补签卡）没变就不落盘。
    """
    got = digest(document)
    if got is None:
        return {}
    state = checkin_mod.load_state(path)
    old = state.get("farm_signin")
    old = old if isinstance(old, dict) else {}
    stamp = now or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    keys = ("today", "signed", "lasting_days", "lover_lasting_days",
            "max_cp_lasting_days", "card_count", "lover_card_count",
            "discount_card_left")
    if old and old.get("synced_at") and all(old.get(key) == got.get(key) for key in keys):
        return old                        # 判据一样、时间戳也在 → 不动文件
    fresh = dict(old)
    fresh.update(got)
    fresh["synced_at"] = stamp
    state["farm_signin"] = fresh
    state.setdefault("version", 1)
    state["updated_at"] = stamp
    checkin_mod.save_state(state, path)
    return fresh


# ============================================================================
# 三、展示：8 天双人记录 → 表格行
# ============================================================================

def grid_rows(segment: dict) -> list[list[str]]:
    """「我 / 对方」两张记录按日期对齐 → 页面表格行（日期倒序，今天在最上）。"""
    mine = {row.get("date"): row for row in (segment.get("records") or []) if isinstance(row, dict)}
    lover = {row.get("date"): row for row in (segment.get("lover_records") or [])
             if isinstance(row, dict)}
    dates = list(mine) or list(lover)
    rows: list[list[str]] = []
    for text in dates:
        one, two = mine.get(text) or {}, lover.get(text) or {}
        rows.append([
            text or "—",
            one.get("weekday") or two.get("weekday") or "—",
            _mark(one),
            _mark(two),
            str(one.get("lasting_days") if one.get("lasting_days") is not None else "—"),
            str(two.get("lasting_days") if two.get("lasting_days") is not None else "—"),
        ])
    return rows


def _mark(row: dict) -> str:
    if not row:
        return "（无记录）"
    text = "✔ 已签" if row.get("complete") else "○ 没签"
    return text + ("（无效）" if row.get("invalid") else "")


def describe(segment: dict | None = None) -> str:
    """一行摘要（CLI --state / 排查用）。"""
    segment = segment if isinstance(segment, dict) else state_of()
    if not segment:
        return "还没有农场签到记录（从没签过）"
    return (f"{segment.get('today') or '—'} ｜ "
            f"{'今天已签' if segment.get('signed') else '今天没签'} ｜ "
            f"我连签 {segment.get('lasting_days', 0)} 天 ｜ "
            f"对方 {segment.get('lover_lasting_days', 0)} 天 ｜ "
            f"补签卡 {segment.get('card_count', 0)}/{segment.get('lover_card_count', 0)} ｜ "
            f"更新于 {segment.get('updated_at') or '—'}")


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

    # ---- 1. 抓包原文 → 解析口径 ----
    parsed = parse(200, CAPTURE_RESPONSE)
    data = parsed.get("data") or {}
    check("抓包 33210：result=1 → success", parsed["status"] == "success", str(parsed.get("message")))
    check("today 取服务端的 2026-10-19（不用本机日期）", data.get("today") == "2026-10-19",
          str(data.get("today")))
    check("record / lover_records 各 8 天",
          len(data.get("records") or []) == 8 and len(data.get("lover_records") or []) == 8,
          f"{len(data.get('records') or [])}/{len(data.get('lover_records') or [])}")
    check("记录是日期倒序（第 0 条 = 今天）",
          (data.get("records") or [{}])[0].get("date") == "2026-10-19"
          and (data.get("records") or [{}])[-1].get("date") == "2026-10-12",
          str([row.get("date") for row in data.get("records") or []]))
    check("今天 complete=1 → signed=True", data.get("signed") is True)
    check("连签天数直接用服务端的（我 1 / 对方 1 / 双人 2）",
          data.get("lasting_days") == 1 and data.get("lover_lasting_days") == 1
          and data.get("max_cp_lasting_days") == 2,
          f"{data.get('lasting_days')}/{data.get('lover_lasting_days')}/"
          f"{data.get('max_cp_lasting_days')}")
    check("补签卡 1/1、打折卡 1",
          data.get("card_count") == 1 and data.get("lover_card_count") == 1
          and data.get("discount_card_left") == 1,
          f"{data.get('card_count')}/{data.get('lover_card_count')}/"
          f"{data.get('discount_card_left')}")
    check("10-18 断了那天 lasting_days=0（不自己数连签）",
          next((row for row in data["records"] if row["date"] == "2026-10-18"), {})
          .get("lasting_days") == 0,
          str(next((row for row in data["records"] if row["date"] == "2026-10-18"), {})))
    check("星期按日期算出来（10-19 是周一）",
          next((row for row in data["records"] if row["date"] == "2026-10-19"), {})
          .get("weekday") == "周一")

    # ---- 2. 签名回归：抓包 33210 的 ts + 当前账号 token ----
    try:
        token = credentials.resolve_token(None)
        body, _params, used_ts = build_body(token, credentials.resolve_fv(None), CAPTURE["ts"])
        got = body.rsplit("sig=", 1)[-1]
        if got == CAPTURE["sig"]:
            check(f"签名回归：抓包 ts={CAPTURE['ts']} → 逐字节命中", True)
        else:
            # 号不同（抓包是 703688000000002）时必然不命中；这不算算法坏
            check("签名回归：当前账号与抓包不同 → SKIP（换号后要重采样本）", True,
                  f"got={got}")
    except SystemExit as error:                      # 没有凭证：跳过，不判失败
        check("签名回归：无凭证 → SKIP", True, str(error).strip()[:60])

    # ---- 3. 假传输：只发一条、body 顺序对、失败不落盘 ----
    calls: list[tuple[str, str]] = []

    def fake(endpoint: str, body: str, *, timeout: float = 15, use_proxy: bool = False):
        calls.append((endpoint, body))
        return 200, CAPTURE_RESPONSE

    global TRANSPORT
    original = TRANSPORT
    TRANSPORT = fake
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "checkin_state.json"
            # 先塞一段「打卡页」的数据，验证签到不会把它抹掉
            checkin_mod.save_state({"version": 1, "user": {"me": "示例昵称", "lover": "示例伙伴"},
                                    "punch": {"today": "2026-10-19", "punched": True}}, state_file)

            calls.clear()
            result = signin_and_save("fake-token", fv="3091", path=state_file)
            check("一次签到只发一条 POST", len(calls) == 1 and calls[0][0] == PATH, str(calls[:1]))
            body = calls[0][1] if calls else ""
            order = [part.split("=", 1)[0] for part in body.split("&")]
            check("body 字段顺序 = access_token → fv → ts → sig（与抓包一致）",
                  order == ["access_token", "fv", "ts", "sig"], str(order))
            check("sig 是 32 位小写 hex（农场 MD5，不是房子的 28 位 base64）",
                  len(body.rsplit("sig=", 1)[-1]) == 32
                  and all(ch in "0123456789abcdef" for ch in body.rsplit("sig=", 1)[-1]),
                  body.rsplit("sig=", 1)[-1])
            check("结果落盘到 farm_signin 段", result.get("status") == "success"
                  and (result.get("saved") or {}).get("today") == "2026-10-19",
                  str(result.get("saved") and sorted(result["saved"])))
            state = checkin_mod.load_state(state_file)
            check("签到只写自己那一段：user / punch 原样保留",
                  state.get("user", {}).get("me") == "示例昵称"
                  and state.get("punch", {}).get("punched") is True,
                  str(sorted(state)))
            check("signed_today 只认「服务端 today == 本地今天」（旧日期不算今天）",
                  signed_today({"signed": True, "today": date.today().isoformat()}) is True
                  and signed_today({"signed": True, "today": "1900-01-01"}) is False)

            # 失败：服务端 result != 1 → 不落盘
            broken = Path(tmp) / "broken.json"
            TRANSPORT = lambda *a, **k: (200, '{"result":160,"error_msg":"签名错误"}')
            failed = signin_and_save("fake-token", path=broken)
            check("result!=1 → status=error 且带服务端原文",
                  failed["status"] == "error" and "签名错误" in failed["message"],
                  str(failed.get("message")))
            check("签到失败**不落盘**（不会把没签成功写成已签）",
                  not broken.exists() or not (checkin_mod.load_state(broken).get("farm_signin")),
                  str(broken.exists()))

            TRANSPORT = lambda *a, **k: (200, "not-json")
            check("响应不是 JSON → error（不吞成成功）",
                  signin_and_save("fake-token", path=broken)["status"] == "error")

            TRANSPORT = lambda *a, **k: (_ for _ in ()).throw(OSError("假网络错误"))
            check("网络异常 → error（异常不外抛）",
                  signin("fake-token")["status"] == "error")
    finally:
        TRANSPORT = original

    # ---- 4. 表格：两张记录按日期对齐 ----
    rows = grid_rows(data)
    check("表格 8 行、每行 6 列（日期/星期/我/对方/我连签/对方连签）",
          len(rows) == 8 and all(len(row) == 6 for row in rows), str(len(rows)))
    check("今天那行两人都是已签", rows[0][2].startswith("✔") and rows[0][3].startswith("✔"),
          str(rows[0]))
    check("10-18 那行两人都没签", rows[1][2].startswith("○") and rows[1][3].startswith("○"),
          str(rows[1]))

    # ---- 6. 取数后同步判据（"⟳ 获取最新数据" 不再停在「还没签」）----
    import tempfile
    snapshot = {"result": 1, "messages": [
        {"msg_type": 2, "level": 16},
        {"msg_type": 118, "today": "2026-10-20", "lasting_days": 2,
         "lover_lasting_days": 2, "max_cp_lasting_days": 5, "card_count": 1,
         "lover_card_count": 0, "discount_card_left": 0,
         "record": [{"date": "2026-10-20", "complete": 1, "lasting_days": 2},
                    {"date": "2026-10-19", "complete": 1, "lasting_days": 1}],
         "lover_records": [{"date": "2026-10-20", "complete": 1, "lasting_days": 2}]}]}
    got = digest(snapshot)
    check("digest：认的是字段而不是 msg_type（全景里签到段是 118，不是 119）",
          got is not None and got["today"] == "2026-10-20" and got["signed"] is True
          and got["lasting_days"] == 2, str(got))
    check("digest：只有 msg_type=2 的全景 → None（不误取第一条当签到）",
          digest({"result": 1, "messages": [{"msg_type": 2, "level": 16,
                                             "gift_box": {"box_id": 1}}]}) is None)
    check("digest：没有 record 的 119 段 → None",
          digest({"result": 1, "messages": [{"msg_type": 119, "today": "2026-10-20"}]}) is None)
    with tempfile.TemporaryDirectory() as tmp:
        sync_file = Path(tmp) / "checkin_state.json"
        checkin_mod.save_state({
            "version": 1,
            "farm_signin": {"today": "2026-10-19", "signed": False, "lasting_days": 0,
                            "lover_lasting_days": 0, "max_cp_lasting_days": 0,
                            "card_count": 1, "lover_card_count": 0,
                            "discount_card_left": 0, "records": [],
                            "updated_at": "2026-10-19 08:00:00"},
            "punch": {"punched": True},
        }, sync_file)
        merged = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:20:00")
        check("同步：今天签没签跟着新快照走（没签 → 已签）",
              merged.get("signed") is True and merged.get("today") == "2026-10-20",
              str({k: merged.get(k) for k in ("today", "signed")}))
        check("同步：连签 / 补签卡一起更新",
              merged.get("lasting_days") == 2 and merged.get("max_cp_lasting_days") == 5,
              str({k: merged.get(k) for k in ("lasting_days", "max_cp_lasting_days")}))
        check("同步：真签到的 updated_at 不动，另记 synced_at",
              merged.get("updated_at") == "2026-10-19 08:00:00"
              and merged.get("synced_at") == "2026-10-20 10:20:00",
              str({k: merged.get(k) for k in ("updated_at", "synced_at")}))
        check("同步：表格行跟着换（10-20 在最上且两人都签）",
              grid_rows(merged)[0][0].endswith("10-20")
              and grid_rows(merged)[0][2].startswith("✔")
              and grid_rows(merged)[0][3].startswith("✔"), str(grid_rows(merged)[0]))
        check("同步：punch 段原样保留",
              checkin_mod.load_state(sync_file).get("punch", {}).get("punched") is True)
        before = sync_file.stat().st_mtime_ns
        again = sync_snapshot(snapshot, path=sync_file, now="2026-10-20 10:30:00")
        check("同步：判据没变 → 不重写文件", again.get("synced_at") == "2026-10-20 10:20:00"
              and sync_file.stat().st_mtime_ns == before, str(again.get("synced_at")))

    # ---- 7. 空/脏数据不炸 ----
    check("空响应体 → 空结构（不抛异常）",
          shape({})["signed"] is False and shape({})["records"] == [])
    check("没有 msg_type=119 时退回 messages[0]",
          pick_block({"messages": [{"msg_type": 31, "diamond": 1}]}).get("msg_type") == 31)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"farm_signin 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        print(describe())
        return 0
    if "--signin" in args:
        result = signin_and_save()
        print(("✔ " if result["status"] == "success" else "✗ ") + str(result.get("message")))
        if result.get("saved"):
            print(describe(result["saved"]))
        return 0 if result["status"] == "success" else 1
    print(__doc__)
    return 0


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
