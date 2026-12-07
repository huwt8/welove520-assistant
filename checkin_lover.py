#!/usr/bin/env python3
"""每日想你（打卡）· 纪念日 · 爱情树 —— **小程序链路**（`mp` / `tree.welove520.com`）。

从哪来
------
用户给的 `qlkj.py`（青龙版「整合助手」）把这几件事串成一条脚本：读我的信息 → 打卡 →
读本月打卡 → 读纪念日 → 跑爱情树日常 → 拼一条 WxPusher 推送。这个模块**只复用它的
接口口径**，把「取数 / 判读 / 落盘」拆开，交给看板的页面和操作层用：

* 推送换成**看板页面**（打卡月历 / 纪念日 / 爱情树状态），要通知也不在这里发；
* 打卡结果、纪念日、树状态各自成段落进 `data/accounts/<id>/checkin_state.json`，
  页面读它、热更新只改字（与农场那套「数据变才就地补丁」一致）；
* 打卡/刷新/树日常都走 `lover_actions` 的**预演 → 确认 → 执行**，与农场按钮同一条纪律。

两条链路，别混
--------------
农场：`sweet.api.welove520.com`，POST 要 `sig`（`lover_sig.py`）+ `fv`；
小程序：`mp.welove520.com/v1/mp/*`、`tree.welove520.com/*`，**只要 access_token，没有 sig**。
同一个账号 token 两条链路通用（2026-10-19 实测：农场 token 直接调 `my/info` 返回 result=1）。

⚠ 对 `qlkj.py` 的两处修正（都在实测数据上验过）
------------------------------------------------
1. **`punchData` 是日期倒序**：下标 0 = 本期最后一天（当月就是「今天」）。
   实测：2026-10-19 打卡前 `0001000000000000000` → 打卡后 `1001000000000000000`，
   新出现的 `1` 在**下标 0**（若按正序应落在下标 18）。qlkj 用 `punch_data_str[:today_day]`
   当正序读，把「到今天为止的连签」写成了「月初连签」——数字碰巧对，说法是错的。
   本模块统一按 `day = len(text) - index` 还原，逐日带日期，跨月还能接着数。
2. **生日/纪念日 `year=0, month=0, day=0` = 用户没填**（不是 1 月 1 日）。
   qlkj 直接 `continue` 跳过，页面就只剩「暂无」；这里分开处理：
   有月日没年份 → 按**每年重复**算下一次；月日都是 0 → 归到「App 里还没填日期」。

可选配置（人写，程序只读）
--------------------------
`data/accounts/<id>/checkin_config.json`：:

    {
      "anniversary_overrides": {"我的生日": "2026-12-14"},
      "tree_watch_ads": true,
      "tree_fertilize_attempts": 3
    }

命令行
------
    python checkin_lover.py --state              # 看本号最近一次落盘的状态
    python checkin_lover.py --refresh            # 只读刷新（不打卡）
    python checkin_lover.py --punch              # 真打卡 + 刷新（会发包）
    python checkin_lover.py --tree               # 爱情树日常（会发包）
    python checkin_lover.py --selftest
"""

from __future__ import annotations

import calendar
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import credentials
import lover_api
import paths

BASE_MP = "https://mp.welove520.com/v1/mp"
BASE_TREE = "https://tree.welove520.com"
HOST_MP = "mp.welove520.com"
HOST_TREE = "tree.welove520.com"

DEFAULT_TIMEOUT = 20.0
RESULT_OK = 1
RESULT_DUPLICATE = 2205
#: 打卡「同一天重复」的结果码（服务端口径；qlkj.py 里就是它）
DUPLICATE_CODES = (RESULT_DUPLICATE,)

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.49(0x18003133) "
      "NetType/WIFI Language/zh_CN")
HEADERS_MP = {
    "Host": HOST_MP,
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": UA,
}
HEADERS_TREE = {
    "Host": HOST_TREE,
    "Connection": "keep-alive",
    "CV": "5.19",
    "content-type": "application/x-www-form-urlencoded",
    "User-Agent": UA,
}

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

#: 测试钩子：`(base, path, data, *, method, timeout, headers) -> dict`
#: 自检把它换成本地假服务，**一个真实请求都不发**；生产路径永远是 `_http_json`。
TRANSPORT: Callable[..., dict] | None = None

#: 测试钩子：状态文件路径覆盖（自检写临时文件，**不碰真账号的打卡记录**）。
STATE_PATH_OVERRIDE: Path | None = None


class CheckinError(Exception):
    """小程序链路的一次失败（网络 / 非 JSON / result != 1）。"""


# ============================================================================
# 一、传输：只有 access_token，没有 sig（与农场链路最大的区别）
# ============================================================================

def _http_json(base: str, path: str, data: dict | None, *, method: str = "POST",
               timeout: float = DEFAULT_TIMEOUT, headers: dict | None = None) -> dict:
    url = f"{base}{path}"
    body = urllib.parse.urlencode(data or {}).encode("utf-8")
    request = urllib.request.Request(
        url, data=(body if method.upper() == "POST" else None),
        headers=dict(headers or {}), method=method.upper())
    # 直连：绕开宿主机可能开着的代理（与 lover_api.post 同一条纪律）
    # 信任库同理走 lover_api.ssl_context()（系统根 + 内置根证书包），见那里的说明
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=lover_api.ssl_context()),
        urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raise CheckinError(f"HTTP {error.code}：{path}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CheckinError(f"网络错误（{path}）：{error}") from error
    try:
        document = json.loads(text)
    except ValueError as error:
        raise CheckinError(f"响应不是 JSON（{path}）：{text[:120]}") from error
    if not isinstance(document, dict):
        raise CheckinError(f"响应不是对象（{path}）：{text[:120]}")
    return document


def _send(base: str, path: str, data: dict | None, *, method: str = "POST",
          timeout: float = DEFAULT_TIMEOUT, headers: dict | None = None) -> dict:
    sender = TRANSPORT or _http_json
    return sender(base, path, data, method=method, timeout=timeout, headers=headers)


def mp_call(token: str, path: str, data: dict | None = None, *, method: str = "GET",
            timeout: float = DEFAULT_TIMEOUT) -> dict:
    """小程序主接口：`/v1/mp/<path>`（GET 走 query，POST 走表单，都带 access_token）。"""
    payload = dict(data or {})
    payload["access_token"] = token
    if method.upper() == "GET":
        document = _send(BASE_MP, f"{path}?{urllib.parse.urlencode(payload)}", None,
                         method="GET", timeout=timeout, headers=HEADERS_MP)
    else:
        document = _send(BASE_MP, path, payload, method="POST", timeout=timeout,
                         headers=HEADERS_MP)
    code = document.get("result")
    if code != RESULT_OK:
        raise CheckinError(f"接口 {path} 返回 result={code}：{document.get('error_msg') or '未知错误'}")
    return document


def tree_call(token: str, path: str, data: dict | None = None, *,
              timeout: float = DEFAULT_TIMEOUT) -> dict:
    """爱情树接口：`tree.welove520.com`，只用来读——**不在这里自动看广告**。"""
    payload = dict(data or {})
    payload["access_token"] = token
    if path in ("/v1/game/tree/op", "/v2/game/tree/ad/view"):
        payload.setdefault("client_time", int(time.time()))
    return _send(BASE_TREE, path, payload, method="POST", timeout=timeout,
                 headers=HEADERS_TREE)


def _tree_result(document: dict) -> dict:
    """树接口的 result → 统一状态（与 qlkj.py 的码表一致）。"""
    code = document.get("result")
    message = str(document.get("error_msg") or "未知错误")
    if code == RESULT_OK:
        return {"status": "success", "code": code, "message": "成功", "data": document}
    if code in (1001, 1002, 1018):
        return {"status": "already_done", "code": code, "message": message, "data": document}
    if code == 1027:
        return {"status": "ad_limit", "code": code, "message": message, "data": document}
    if code in (1003, 1029):
        return {"status": "condition", "code": code, "message": message, "data": document}
    return {"status": "error", "code": code, "message": message, "data": document}


# ============================================================================
# 二、基础接口：我的信息 / 打卡 / 打卡记录 / 纪念日 / 爱情树
# ============================================================================

def my_info(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    return mp_call(token, "/my/info", None, method="GET", timeout=timeout)


def daily_punch(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """打一次卡（`daily/miss`）。成功 / 今天已打过 都不算失败。"""
    document = _send(BASE_MP, "/daily/miss",
                     {"form_id": "0", "access_token": token},
                     method="POST", timeout=timeout, headers=HEADERS_MP)
    code = document.get("result")
    if code == RESULT_OK:
        return {"status": "success", "code": code, "message": "想念宝宝成功"}
    if code in DUPLICATE_CODES:
        return {"status": "duplicate", "code": code, "message": "今天已经想过宝宝啦"}
    message = str(document.get("error_msg") or "未知错误")
    return {"status": "error", "code": code, "message": f"打卡失败：{message}（result={code}）"}


def punch_record(token: str, year: int, month: int, *,
                 timeout: float = DEFAULT_TIMEOUT) -> dict:
    """某个月的打卡记录（`daily/miss/record`）→ 那一行原生数据。"""
    document = mp_call(token, "/daily/miss/record",
                       {"begin_year": int(year), "begin_month": int(month)},
                       method="POST", timeout=timeout)
    rows = [row for row in (document.get("rows") or []) if isinstance(row, dict)]
    return rows[0] if rows else {}


def anniversaries(token: str, *, timeout: float = DEFAULT_TIMEOUT,
                  today: date | None = None) -> dict:
    """纪念日列表 → `{"items": [...], "unset": [...], "overrides": {...}}`。

    服务端每条形如 `{"result":1, "anni":{desc, date_type, year, month, day, ...}}`；
    `date_type=1` 是生日（App 里可是只填月日、年份留 0）。年份/月日全 0 = **没填**。
    """
    today = today or date.today()
    document = mp_call(token, "/anni/list", {}, method="POST", timeout=timeout)
    overrides = dict(load_config().get("anniversary_overrides") or {})
    items, unset = [], []
    for entry in document.get("annis") or []:
        if not isinstance(entry, dict) or entry.get("result") != 1:
            continue
        anni = entry.get("anni") or {}
        desc = str(anni.get("desc") or "未命名").strip()
        year = _int(anni.get("year"))
        month = _int(anni.get("month"))
        day = _int(anni.get("day"))
        sub_type = _int(anni.get("sub_type"))
        # ⚠ 服务端 `date_type` 恒为 0（实测），生日只能从 `sub_type` 认：
        # 20001 / 20002 = 对方的生日 / 我的生日；描述里带「生日」也算（用户自定义条目）。
        kind = ("birthday"
                if _int(anni.get("date_type")) == 1 or sub_type in (20001, 20002)
                or "生日" in desc else "anni")
        if not (month and day and 1 <= month <= 12 and 1 <= day <= 31):
            unset.append({"desc": desc, "kind": kind,
                          "raw": {"year": year, "month": month, "day": day,
                                  "sub_type": sub_type}})
            continue
        item = _anniversary_item(desc, kind, year, month, day,
                                 annual=(_int(anni.get("repeat_type")) == 1 or not year),
                                 today=today)
        override = overrides.get(desc)
        if override:
            applied = _apply_override(item, override, today)
            if applied:
                item.update(applied)
                item["override"] = True
        items.append(item)
    items.sort(key=lambda item: (
        0 if item.get("days_left") is not None and item["days_left"] >= 0 else 1,
        item.get("days_left") if item.get("days_left") is not None else 10 ** 6,
        -(item.get("days_passed") or 0)))
    return {"items": items, "unset": unset, "overrides": overrides,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def _anniversary_item(desc: str, kind: str, year: int, month: int, day: int, *,
                      annual: bool, today: date) -> dict:
    """一条纪念日 → 统一口径（下一次是哪天、还有几天 / 已经过了几天）。"""
    item = {"desc": desc, "kind": kind, "annual": bool(annual),
            "date": f"{year:04d}-{month:02d}-{day:02d}" if year else f"{month:02d}-{day:02d}",
            "raw": {"year": year, "month": month, "day": day},
            "next": "", "days_left": None, "days_passed": None, "override": False,
            "configured": True}
    if year:
        try:
            started = date(year, month, day)
        except ValueError:                      # 2 月 29 日这类，年份不合法就当没填年份
            started = None
        if started is not None and started <= today:
            item["days_passed"] = (today - started).days
        elif started is not None:
            item["days_left"] = (started - today).days
            item["next"] = started.isoformat()
    if annual or not year:
        target = _next_annual(today, month, day)
        if target is not None:
            item["next"] = target.isoformat()
            item["days_left"] = (target - today).days
    return item


def _next_annual(today: date, month: int, day: int) -> date | None:
    """今年这一次（没过就今年，过了就明年）；2 月 29 日往后找最近的闰年。"""
    for offset in range(0, 9):
        try:
            candidate = date(today.year + offset, month, day)
        except ValueError:
            continue                            # 今年没有 2 月 29 日
        if candidate >= today:
            return candidate
    return None


def _apply_override(item: dict, value: object, today: date) -> dict:
    """`checkin_config.json` 里的生日覆盖：`{"描述": "YYYY-MM-DD"}`。"""
    try:
        target = datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return {}
    out = {"override": True, "next": target.isoformat(),
           "days_left": (target - today).days if target >= today else None}
    if target < today:
        out["days_passed"] = (today - target).days
    return out


def tree_status(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """爱情树当前状态（`/v2/game/tree/getInfo`）→ 页面要用的那几个数。"""
    document = tree_call(token, "/v2/game/tree/getInfo", None, timeout=timeout)
    if document.get("result") != RESULT_OK:
        raise CheckinError(f"爱情树状态读取失败：{document.get('error_msg') or document.get('result')}")
    vessel = (document.get("heart_vessels") or [{}])[0] or {}
    return {
        "level": _int(document.get("level")),
        "growth": _int(document.get("growth")) or _int(document.get("level_growth")),
        "next_level_growth": _int(document.get("next_level_growth")),
        "stage": _int(document.get("stage")),
        "lasting_days": _int(document.get("lasting_days")),
        "lover_lasting_days": _int(document.get("lover_lasting_days")),
        "hearts": _int(vessel.get("hearts")),
        "heart_capacity": _int(vessel.get("capacity")),
        "heart_left_count": _int(vessel.get("left_count")),
        "fertilizer_left": _int(document.get("fertilizer_left")),
        "needs_water": _int(document.get("lack_water")) == 1,
        "needs_sun": _int(document.get("lack_sunlight")) == 1,
        "lover_needs_water": _int(document.get("lover_lack_water")) == 1,
        "lover_needs_sun": _int(document.get("lover_lack_sunlight")) == 1,
        "lover_name": str(document.get("lover_nick_name") or ""),
        "tree_code": str(document.get("tree_code") or ""),
        "to_tomorrow_ms": _int(document.get("to_tomorrow_ms")),
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ============================================================================
# 三、打卡字符串 → 每天到底想没想（本模块最需要说清楚的一段）
# ============================================================================

def parse_punch(row: dict, *, today: date | None = None) -> dict:
    """把一行 `daily/miss/record` 解析成「逐日」结构。

    ⚠ **下标 0 = 本期最后一天**（日期倒序）：
    `day = len(punchData) - index`。当月服务端只给到「今天」这么长，
    所以下标 0 就是今天；整月（30/31 天）时下标 0 = 月末那一天。
    """
    today = today or date.today()
    text = str(row.get("punchData") or "")
    valid = _int(row.get("validDays")) or len(text)
    year, month = _month_of(row, today)
    days_in_month = calendar.monthrange(year, month)[1]
    by_day: dict[int, str] = {}
    if text:
        # 字符串长度可能等于 validDays（当月截断）或整月；两种都按「倒序」还原
        for index, char in enumerate(text):
            day = len(text) - index
            if 1 <= day <= days_in_month:
                by_day[day] = char
    days = []
    for day in range(1, days_in_month + 1):
        date_obj = date(year, month, day)
        char = by_day.get(day, "")
        future = date_obj > today
        days.append({
            "day": day, "date": date_obj.isoformat(),
            "weekday": WEEKDAYS[date_obj.weekday()],
            "char": char,
            "punched": (char == "1") if char else False,
            "future": future,
        })
    return {"year": year, "month": month, "valid_days": valid,
            "days": days, "days_in_month": days_in_month,
            "raw": {"date": row.get("date"), "punchData": text,
                    "validDays": row.get("validDays"),
                    "restoreData": row.get("restoreData")}}


def analyze(rows: list[dict], *, today: date | None = None) -> dict:
    """本月 + 上月（可多张）→ 页面直接能画的一整块。

    返回里同时给「本月逐日」「连签」「最长」「漏签」「今天想没想」，
    跨月连签靠 `rows` 里多带几个月（`daily_round(months=2)` 就是这么取的）。
    """
    today = today or date.today()
    rows = [row for row in rows or [] if isinstance(row, dict)]
    current = None
    for row in rows:
        parsed = parse_punch(row, today=today)
        if (parsed["year"], parsed["month"]) == (today.year, today.month):
            current = parsed
    if current is None:
        current = {"year": today.year, "month": today.month, "valid_days": 0,
                   "days": parse_punch({}, today=today)["days"],
                   "days_in_month": calendar.monthrange(today.year, today.month)[1],
                   "raw": {}}
    # 所有月份合成一张「日期 → 想没想」的表（连签要跨月）
    calendar_map: dict[date, bool] = {}
    for row in rows:
        parsed = parse_punch(row, today=today)
        for day in parsed["days"]:
            if day["future"] or not day["char"]:
                continue
            calendar_map[date.fromisoformat(day["date"])] = day["punched"]

    elapsed_days = [day for day in current["days"] if not day["future"]]
    punched = [day for day in elapsed_days if day["punched"]]
    missed = [day["date"] for day in elapsed_days if not day["punched"]]
    streak = _streak(calendar_map, today, inclusive=True)
    streak_before = _streak(calendar_map, today - timedelta(days=1), inclusive=True)
    return {
        "year": current["year"], "month": current["month"], "days": current["days"],
        "days_in_month": current["days_in_month"], "valid_days": current["valid_days"],
        "elapsed": len(elapsed_days), "punched": len(punched),
        "rate": round(len(punched) / len(elapsed_days) * 100, 1) if elapsed_days else 0.0,
        "missed": missed, "streak": streak, "streak_before_today": streak_before,
        "best": _best_streak(elapsed_days), "today_punched": calendar_map.get(today),
        "raw": current["raw"],
    }


def _streak(calendar_map: dict[date, bool], start: date, *, inclusive: bool = True) -> int:
    """从 `start` 往回数连续「想过了」的天数（缺数据即停，不猜）。"""
    count = 0
    cursor = start
    if not inclusive:
        cursor -= timedelta(days=1)
    while calendar_map.get(cursor) is True:
        count += 1
        cursor -= timedelta(days=1)
    return count


def _best_streak(days: list[dict]) -> int:
    best = run = 0
    for day in days:
        run = run + 1 if day["punched"] else 0
        best = max(best, run)
    return best


# ============================================================================
# 四、落盘：状态 / 配置
# ============================================================================

def state_path() -> Path:
    return Path(STATE_PATH_OVERRIDE) if STATE_PATH_OVERRIDE else paths.CHECKIN_STATE_PATH


def config_path() -> Path:
    return paths.CHECKIN_CONFIG_PATH


def load_state(path: Path | str | None = None) -> dict:
    """读本号最近一次的状态；文件不存在/坏了 → 空字典（页面按「还没刷新」画）。"""
    target = Path(path) if path is not None else state_path()
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def save_state(state: dict, path: Path | str | None = None) -> dict:
    """原子写（tmp → replace）：断电不会留下半个 JSON。"""
    target = Path(path) if path is not None else state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".checkin.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2, sort_keys=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    except Exception:  # noqa: BLE001 —— 落盘失败清理临时文件，异常交给调用方
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return state


def state_signature(path: Path | str | None = None) -> str:
    """状态文件指纹（给看板的「数据变没变」用）：mtime+size，不读内容。"""
    target = Path(path) if path is not None else state_path()
    try:
        stat = target.stat()
    except OSError:
        return "none"
    return f"{stat.st_mtime_ns}:{stat.st_size}"


CONFIG_DEFAULTS = {
    "anniversary_overrides": {},
    "tree_watch_ads": True,
    "tree_fertilize_attempts": 3,
}


def load_config(path: Path | str | None = None) -> dict:
    target = Path(path) if path is not None else config_path()
    config = {key: (dict(value) if isinstance(value, dict) else value)
              for key, value in CONFIG_DEFAULTS.items()}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return config
    if not isinstance(raw, dict):
        return config
    overrides = raw.get("anniversary_overrides")
    if isinstance(overrides, dict):
        config["anniversary_overrides"] = {str(k): str(v) for k, v in overrides.items()}
    if "tree_watch_ads" in raw:
        config["tree_watch_ads"] = bool(raw["tree_watch_ads"])
    attempts = _int(raw.get("tree_fertilize_attempts"))
    if attempts is not None:
        config["tree_fertilize_attempts"] = max(0, min(9, attempts))
    return config


def today_punched(state: dict | None = None, *, today: date | None = None) -> bool:
    """本地状态说「今天想过了吗」（只认当天，跨天自动失效）。"""
    state = state if isinstance(state, dict) else load_state()
    punch = state.get("punch") or {}
    return bool(punch.get("punched")) and str(punch.get("today") or "") == (today or date.today()).isoformat()


# ============================================================================
# 五、两个入口：daily_round（可能发打卡）/ collect（只读）
# ============================================================================

def daily_round(token: str | None = None, *, punch: bool = True, tree: bool = False,
                months: int = 2, timeout: float = DEFAULT_TIMEOUT,
                path: Path | str | None = None, now: datetime | None = None) -> dict:
    """一轮日常：读信息 →（按需）打卡 → 读本月打卡 → 读纪念日 →（按需）爱情树。

    返回 `{"state", "lines", "errors", "sent", "ok", "punched"}`；**单步失败不中断**
    （打卡失败照样把记录/纪念日读回来，页面至少不是空的）。
    """
    token = credentials.resolve_mp_token(token)
    now = now or datetime.now()
    today = now.date()
    state = load_state(path)
    lines: list[str] = []
    errors: list[str] = []
    sent = 0

    info = my_info(token, timeout=timeout)
    sent += 1
    state["user"] = profile_of(info, today=today)
    lines.append(f"账号：{state['user']['me']} & {state['user']['lover']}"
                 + (f"，在一起第 {state['user']['days_together']} 天"
                    if state["user"].get("days_together") else ""))

    punch_info = dict(state.get("punch") or {})
    if punch and not today_punched(state, today=today):
        result = daily_punch(token, timeout=timeout)
        sent += 1
        punched_now = result["status"] in ("success", "duplicate")
        punch_info = {"today": today.isoformat(), "punched": punched_now,
                      "at": now.strftime("%Y-%m-%d %H:%M:%S"),
                      "status": result["status"], "message": result["message"]}
        lines.append(("✔ " if punched_now else "✗ ") + result["message"])
        if not punched_now:
            errors.append(result["message"])
    elif punch:
        lines.append(f"今天已经想过宝宝啦（{punch_info.get('at') or '—'}）—— 不重复发")
        punch_info.setdefault("today", today.isoformat())
        punch_info.setdefault("punched", True)
        punch_info.setdefault("message", "今天已经想过宝宝啦")

    rows, month = _read_months(token, today, months, timeout, errors)
    sent += max(1, months) if rows else 0
    state["month"] = month
    if month["elapsed"]:
        lines.append(f"本月想你 {month['punched']}/{month['elapsed']} 天"
                     f"（{month['rate']}%），连签 {month['streak']} 天")
    if punch_info.get("punched") and month.get("today_punched") is False:
        note = "⚠ 服务端打卡记录里还没看到今天（刚过零点或跨天，稍后刷新即可）"
        lines.append(note)
        punch_info["punched"] = False
        punch_info["message"] = note

    try:
        anni = anniversaries(token, timeout=timeout, today=today)
        sent += 1
        state["anniversaries"] = anni
        upcoming = [item for item in anni["items"]
                    if item.get("days_left") is not None and item["days_left"] >= 0]
        if upcoming:
            head = upcoming[0]
            lines.append(f"下一个重要日子：{head['desc']} 还有 {head['days_left']} 天"
                         f"（{head['next']}）")
        elif anni["items"]:
            lines.append("纪念日都过了（或还没填日期）")
    except CheckinError as error:
        errors.append(str(error))
        lines.append(f"✗ 纪念日读取失败：{error}")

    if tree:
        try:
            status, tasks = tree_daily(token, timeout=timeout, sleep=0.8)
            sent += 1 + len([t for t in tasks if t["status"] in ("success", "already_done")])
            state["tree"] = status
            state["tree_tasks"] = tasks
            for task in tasks:
                mark = {"success": "✔", "already_done": "✔", "skipped": "·",
                        "ad_limit": "⚠", "condition": "·"}.get(task["status"], "✗")
                lines.append(f"{mark} 爱情树 · {task['task']}：{task['message']}")
        except CheckinError as error:
            errors.append(str(error))
            lines.append(f"✗ 爱情树：{error}")

    state.update({"version": 1, "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                  "fetched_ms": int(now.timestamp() * 1000),
                  "punch": punch_info, "errors": errors})
    save_state(state, path)
    return {"state": state, "lines": lines, "errors": errors, "sent": sent,
            "ok": not errors, "punched": bool(punch_info.get("punched"))}


def collect(token: str | None = None, *, with_tree: bool = True, months: int = 2,
            timeout: float = DEFAULT_TIMEOUT, path: Path | str | None = None,
            now: datetime | None = None) -> dict:
    """**只读**刷新：打卡记录 / 纪念日 / 爱情树状态 —— 一条打卡都不发。"""
    token = credentials.resolve_mp_token(token)
    now = now or datetime.now()
    today = now.date()
    state = load_state(path)
    lines: list[str] = []
    errors: list[str] = []
    sent = 0

    info = my_info(token, timeout=timeout)
    sent += 1
    state["user"] = profile_of(info, today=today)

    rows, month = _read_months(token, today, months, timeout, errors)
    sent += max(1, months) if rows else 0
    state["month"] = month
    previous = dict(state.get("punch") or {})
    punched = bool(month.get("today_punched"))
    state["punch"] = {
        "today": today.isoformat(), "punched": punched,
        "at": previous.get("at") if punched and previous.get("today") == today.isoformat() else "",
        "status": "read", "message": "今天已经想过宝宝啦" if punched else "今天还没想你",
    }
    lines.append(f"本月想你 {month['punched']}/{month['elapsed']} 天"
                 f"（{month['rate']}%），连签 {month['streak']} 天"
                 if month["elapsed"] else "本月还没有打卡记录")

    try:
        state["anniversaries"] = anniversaries(token, timeout=timeout, today=today)
        sent += 1
    except CheckinError as error:
        errors.append(str(error))
        lines.append(f"✗ 纪念日读取失败：{error}")

    if with_tree:
        try:
            state["tree"] = tree_status(token, timeout=timeout)
            sent += 1
        except CheckinError as error:
            errors.append(str(error))
            lines.append(f"✗ 爱情树状态读取失败：{error}")

    state.update({"version": 1, "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                  "fetched_ms": int(now.timestamp() * 1000), "errors": errors})
    save_state(state, path)
    return {"state": state, "lines": lines, "errors": errors, "sent": sent,
            "ok": not errors, "punched": punched}


def profile_of(info: dict, *, today: date | None = None) -> dict:
    """`my/info` → 页面要的「我是谁 / 和谁 / 在一起多久」。"""
    user = info.get("user") or {}
    lover = info.get("lover") or {}
    anni = info.get("anni") or {}
    days = _int(anni.get("days_count")) or _int(info.get("lover_days"))
    year, month, day = _int(anni.get("year")), _int(anni.get("month")), _int(anni.get("day"))
    since = f"{year:04d}-{month:02d}-{day:02d}" if year and month and day else ""
    return {
        "me": str(user.get("nick_name") or "我"),
        "lover": str(lover.get("nick_name") or "对方"),
        "me_avatar": str(user.get("head_url") or ""),
        "lover_avatar": str(lover.get("head_url") or ""),
        "days_together": abs(int(days)) if days is not None else None,
        "since": since,
        "desc": str(anni.get("desc") or "我们在一起"),
        "is_vip": bool(info.get("is_vip")),
    }


def _read_months(token: str, today: date, months: int, timeout: float,
                 errors: list[str]) -> tuple[list[dict], dict]:
    """读最近 `months` 个月的打卡记录（本月在前）→ `(原始行, analyze 结果)`。"""
    rows: list[dict] = []
    for offset in range(max(1, int(months or 1))):
        year, month = _shift_month(today.year, today.month, -offset)
        try:
            row = punch_record(token, year, month, timeout=timeout)
        except CheckinError as error:
            errors.append(str(error))
            break
        if row:
            rows.append(row)
    return rows, analyze(rows, today=today)


# ============================================================================
# 六、爱情树日常（浇水 / 晒太阳 / 爱心 / 施肥）
# ============================================================================

def tree_daily(token: str | None = None, *, watch_ads: bool | None = None,
               attempts: int | None = None, timeout: float = DEFAULT_TIMEOUT,
               sleep: float = 0.8) -> tuple[dict, list[dict]]:
    """跑一遍爱情树日常 → `(最新状态, 每件事的结果)`。

    顺序与 qlkj.py 一致：先看状态（缺不缺水火）→ 登录奖励 → 浇水 → 晒太阳 →
    随机爱心 → 容器爱心 → 按剩余次数施肥（最多 `attempts` 次）。
    每一步**单独成败**：某一步失败只记一条，不影响后面的。
    """
    token = credentials.resolve_mp_token(token)
    config = load_config()
    watch_ads = config["tree_watch_ads"] if watch_ads is None else bool(watch_ads)
    attempts = config["tree_fertilize_attempts"] if attempts is None else int(attempts)

    before = tree_status(token, timeout=timeout)
    tasks: list[dict] = []

    def run(name: str, func: Callable[[], dict], *, enabled: bool = True,
            skip: str = "条件不满足") -> None:
        if not enabled:
            tasks.append({"task": name, "status": "skipped", "message": skip})
            return
        try:
            result = func()
        except CheckinError as error:
            tasks.append({"task": name, "status": "error", "message": str(error)})
            return
        tasks.append({"task": name, "status": result["status"],
                      "message": result.get("message", "")})
        if sleep and result["status"] == "success":
            time.sleep(sleep)

    run("每日登录奖励", lambda: _login_reward(token, watch_ads, timeout))
    run("浇水", lambda: _tree_op(token, 1, timeout),
        enabled=bool(before.get("needs_water")), skip="树当前不需要浇水")
    run("晒太阳", lambda: _tree_op(token, 2, timeout),
        enabled=bool(before.get("needs_sun")), skip="树当前不需要晒太阳")
    run("随机爱心", lambda: _random_hearts(token, watch_ads, timeout))
    run("容器爱心", lambda: _collect_hearts(token, watch_ads, timeout))

    left = int(before.get("fertilizer_left") or 0)
    total = max(0, min(int(attempts or 0), left))
    if total <= 0:
        tasks.append({"task": "施肥", "status": "skipped",
                      "message": f"无需施肥（剩余 {left} 次）"})
    else:
        done = 0
        for index in range(total):
            try:
                result = _fertilize(token, timeout)
            except CheckinError as error:
                tasks.append({"task": f"施肥 第 {index + 1} 次", "status": "error",
                              "message": str(error)})
                break
            if result["status"] == "success":
                done += 1
                tasks.append({"task": f"施肥 第 {index + 1} 次", "status": "success",
                              "message": result["message"]})
                if index < total - 1 and sleep:
                    time.sleep(max(sleep, 1.0))
            else:
                tasks.append({"task": f"施肥 第 {index + 1} 次", "status": result["status"],
                              "message": result["message"]})
                break
        if done:
            tasks.append({"task": "施肥", "status": "success",
                          "message": f"成功 {done} 次"})

    try:
        after = tree_status(token, timeout=timeout)
    except CheckinError:                        # 收尾读失败不该把已经做完的事抹掉
        after = before
    return after, tasks


def _tree_op(token: str, op: int, timeout: float) -> dict:
    name = {1: "浇水", 2: "晒太阳"}.get(int(op), f"操作 {op}")
    result = _tree_result(tree_call(token, "/v1/game/tree/op", {"op": int(op)}, timeout=timeout))
    if result["status"] == "success":
        growth = _int(result["data"].get("growth_increase")) or 0
        result["message"] = f"{name}成功，成长 +{growth}"
    elif result["status"] == "already_done":
        result["message"] = f"{name}：{result['message'] or '今天已经做过了'}"
    return result


def _watch_ad(token: str, ad_type: str, action: int, page: str = "world",
              scene: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> bool:
    params = {"play_id": int(time.time()), "action": int(action),
              "ad_id": ad_type, "page": page}
    if scene:
        params["scene"] = scene
    result = _tree_result(tree_call(token, "/v1/game/tree/fairyland/hearts/ad/view",
                                    params, timeout=timeout))
    return result["status"] in ("success", "ad_limit")


def _collect_hearts(token: str, watch_ads: bool, timeout: float) -> dict:
    by_ad = _watch_ad(token, "tree_double", 2, "world", timeout=timeout) if watch_ads else False
    result = _tree_result(tree_call(token, "/v1/game/tree/fairyland/hearts/vessel/take",
                                    {"type": 2, "by_ad": 1 if by_ad else 0}, timeout=timeout))
    if result["status"] == "success":
        hearts = _int(result["data"].get("hearts")) or 0
        result["message"] = f"{'广告加倍' if by_ad else '普通'}领取容器爱心 {hearts} 颗"
    return result


def _random_hearts(token: str, watch_ads: bool, timeout: float) -> dict:
    if watch_ads:
        _watch_ad(token, "plane", 3, "world", "fairyland", timeout=timeout)
    result = _tree_result(tree_call(token, "/v1/game/tree/fairyland/hearts/random/take",
                                    {"id": 0}, timeout=timeout))
    if result["status"] == "success":
        hearts = _int(result["data"].get("hearts")) or 0
        result["message"] = f"领取随机爱心 {hearts} 颗"
    return result


def _login_reward(token: str, watch_ads: bool, timeout: float) -> dict:
    by_ad = _watch_ad(token, "day", 4, "world", timeout=timeout) if watch_ads else False
    result = _tree_result(tree_call(token, "/v1/game/tree/fairyland/login/reward",
                                    {"by_ad": 1 if by_ad else 0}, timeout=timeout))
    if result["status"] == "success":
        hearts = _int(result["data"].get("hearts")) or 0
        result["message"] = f"领取每日登录奖励 {hearts} 颗爱心"
    return result


def _fertilize(token: str, timeout: float) -> dict:
    result = _tree_result(tree_call(token, "/v2/game/tree/ad/view",
                                    {"play_id": int(time.time()), "ad_plat": 4},
                                    timeout=timeout))
    if result["status"] == "success":
        growth = _int(result["data"].get("growth_increase")) or 0
        result["message"] = f"施肥成功，成长 +{growth}"
    return result


# ============================================================================
# 工具
# ============================================================================

def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _month_of(row: dict, today: date) -> tuple[int, int]:
    text = str(row.get("date") or "")
    try:
        year, month = text.split("-")[:2]
        return int(year), int(month)
    except (ValueError, IndexError):
        return today.year, today.month


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = (year * 12 + month - 1) + delta
    return index // 12, index % 12 + 1


def describe(state: dict | None = None) -> str:
    """一行摘要（CLI `--state` / 排查用）。"""
    state = state if isinstance(state, dict) else load_state()
    if not state:
        return "还没有打卡数据（从没刷新过）"
    user = state.get("user") or {}
    month = state.get("month") or {}
    punch = state.get("punch") or {}
    return (f"{user.get('me')} & {user.get('lover')} ｜ {state.get('updated_at') or '—'} ｜ "
            f"{'今天想过了' if punch.get('punched') else '今天还没想你'} ｜ "
            f"本月 {month.get('punched', 0)}/{month.get('elapsed', 0)} 天 ｜ "
            f"连签 {month.get('streak', 0)} 天")


# ============================================================================
# 自检（全部走本地假传输，一个真实请求都不发）
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    today = date(2026, 10, 19)

    # ---- 打卡字符串：倒序 + 逐日 + 连签 ----
    row = {"date": "2026-10", "punchData": "1110000000000000000", "validDays": 19,
           "restoreData": "0000000000000000000"}
    parsed = parse_punch(row, today=today)
    check("punchData 下标 0 = 今天（不是本月 1 号）",
          parsed["days"][18]["punched"] and parsed["days"][18]["date"] == "2026-10-19",
          str(parsed["days"][18]))
    check("下标 0/1/2 = 19/18/17 号（倒序还原）",
          [d["day"] for d in parsed["days"] if d["punched"]] == [17, 18, 19],
          str([d["day"] for d in parsed["days"] if d["punched"]]))
    analysis = analyze([row], today=today)
    check("连签 = 3（今天往前连续）", analysis["streak"] == 3, str(analysis["streak"]))
    check("本月已过 19 天、打卡 3 天、完成率 15.8%",
          analysis["elapsed"] == 19 and analysis["punched"] == 3
          and analysis["rate"] == 15.8,
          f"{analysis['elapsed']}/{analysis['punched']}/{analysis['rate']}")
    check("今天想过了 → today_punched=True", analysis["today_punched"] is True)
    check("未来日期被标成 future（月历要区分「还没到」）",
          analysis["days"][18]["future"] is False
          and analysis["days"][19]["future"] is True)

    # ---- 只打过 16 号：今天没打 → 连签 0，昨天为止 0 ----
    gap = {"date": "2026-10", "punchData": "0001000000000000000", "validDays": 19}
    gap_analysis = analyze([gap], today=today)
    check("今天没打卡 → streak=0（不假装连续）",
          gap_analysis["streak"] == 0 and gap_analysis["today_punched"] is False,
          str(gap_analysis["streak"]))
    check("16 号那个 1 被还原到 16 号", gap_analysis["days"][15]["punched"],
          str([d["day"] for d in gap_analysis["days"] if d["punched"]]))

    # ---- 跨月连签：上月整月 + 本月前 3 天 ----
    september = {"date": "2026-09", "punchData": "1" * 30, "validDays": 30}
    october = {"date": "2026-10", "punchData": "1110000000000000000", "validDays": 19}
    cross = analyze([october, september], today=today)
    check("跨月连签接着数（9 月整月 + 10 月 1~3 号）", cross["streak"] == 3,
          str(cross["streak"]))
    check("本月统计只算本月（不含 9 月那 30 天）", cross["punched"] == 3,
          str(cross["punched"]))
    check("本月最长连签 = 3", cross["best"] == 3, str(cross["best"]))

    # ---- 纪念日：有年份 / 只有月日 / 完全没填 ----
    annual = _anniversary_item("伙伴的生日", "birthday", 0, 12, 14, annual=True, today=today)
    check("只有月日的生日 → 下一次是今年 12-14，还有 56 天",
          annual["days_left"] == 56 and annual["next"] == "2026-12-14",
          f"{annual['days_left']} {annual['next']}")
    passed = _anniversary_item("我的生日", "birthday", 0, 3, 2, annual=True, today=today)
    check("今年已过的生日 → 顺延到明年 03-02",
          passed["next"] == "2027-03-02" and passed["days_left"] == 134,
          f"{passed['next']} {passed['days_left']}")
    once = _anniversary_item("我们在一起", "anni", 2026, 1, 8, annual=False, today=today)
    check("有年份且不重复 → 只算已过 284 天",
          once["days_passed"] == 284 and once["days_left"] is None, str(once))
    check("2 月 29 日的生日 → 顺延到最近的闰年（2028-02-29）",
          _next_annual(today, 2, 29) == date(2028, 2, 29), str(_next_annual(today, 2, 29)))
    check("覆盖日期生效", _apply_override(dict(once), "2026-12-24", today)["days_left"] == 66,
          str(_apply_override(dict(once), "2026-12-24", today)))

    # ---- 假传输：确认「打卡只发一次 / 刷新不发打卡」----
    calls: list[tuple[str, str, dict]] = []

    def fake(base: str, path: str, data: dict | None, *, method: str = "POST",
             timeout: float = 15, headers: dict | None = None) -> dict:
        calls.append((base, path, dict(data or {})))
        # ⚠ GET 的 path 带 query（`/my/info?access_token=…`），所以这里用 `in` 不用 endswith
        if "/my/info" in path:
            return {"result": 1,
                    "user": {"nick_name": "示例昵称", "head_url": "u"},
                    "lover": {"nick_name": "示例伙伴", "head_url": "l"},
                    "anni": {"year": 2026, "month": 1, "day": 8, "days_count": 284,
                             "desc": "我们在一起"}}
        if path.endswith("/daily/miss"):
            return {"result": 1}
        if path.endswith("/daily/miss/record"):
            return {"result": 1, "rows": [_record_for(int(data.get("begin_month", 10)))]}
        if path.endswith("/anni/list"):
            return {"result": 1, "annis": [
                {"result": 1, "anni": {"desc": "我们在一起", "year": 2026, "month": 1,
                                       "day": 8, "days_count": 284}},
                {"result": 1, "anni": {"desc": "伙伴的生日", "year": 0, "month": 0,
                                       "day": 0, "date_type": 0, "sub_type": 20001}},
            ]}
        if path.endswith("/tree/getInfo"):
            return {"result": 1, "level": 3, "growth": 12, "next_level_growth": 175,
                    "lack_water": 0, "lack_sunlight": 1, "fertilizer_left": 1,
                    "heart_vessels": [{"hearts": 120, "capacity": 120, "left_count": 6}]}
        if path.endswith("/login/reward"):
            return {"result": 1, "hearts": 20}
        if path.endswith("/tree/op"):
            return {"result": 1, "growth_increase": 5}
        if path.endswith("/random/take"):
            return {"result": 1, "hearts": 10}
        if path.endswith("/vessel/take"):
            return {"result": 1, "hearts": 120}
        if path.endswith("/ad/view"):
            return {"result": 1, "growth_increase": 8}
        return {"result": 1}

    def _record_for(month: int) -> dict:
        if month == 10:
            return {"date": "2026-10", "punchData": "1110000000000000000", "validDays": 19}
        if month == 9:
            return {"date": "2026-09", "punchData": "1" * 30, "validDays": 30}
        return {"date": f"2026-{month:02d}", "punchData": "", "validDays": 0}

    global TRANSPORT
    original = TRANSPORT
    TRANSPORT = fake
    try:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "checkin_state.json"
            now = datetime(2026, 10, 19, 14, 30)
            calls.clear()
            result = daily_round("fake-token", months=2, path=state_file, now=now)
            check("daily_round 成功且发了 1 次打卡",
                  result["ok"] and result["punched"]
                  and sum(1 for _b, p, _d in calls if p.endswith("/daily/miss")) == 1,
                  str(result["lines"]))
            check("打卡请求带 form_id=0 与 access_token",
                  any(p.endswith("/daily/miss") and d.get("form_id") == "0"
                      and d.get("access_token") == "fake-token" for _b, p, d in calls),
                  str([d for _b, p, d in calls if p.endswith("/daily/miss")]))
            check("状态落盘（含逐日/纪念日/账号）",
                  state_file.is_file() and result["state"]["month"]["elapsed"] == 19
                  and result["state"]["user"]["me"] == "示例昵称",
                  str(sorted(result["state"])))
            first_calls = len(calls)
            again = daily_round("fake-token", months=2, path=state_file, now=now)
            check("同一天再跑一轮 → **一条打卡都不发**",
                  sum(1 for _b, p, _d in calls[first_calls:] if p.endswith("/daily/miss")) == 0,
                  str(again["lines"]))
            check("当天已打过时说明里写清楚", any("已经想过" in line for line in again["lines"]),
                  str(again["lines"]))

            calls.clear()
            collected = collect("fake-token", months=2, path=state_file, now=now)
            check("collect 是只读：一条 /daily/miss 都不发",
                  collected["ok"]
                  and not any(p.endswith("/daily/miss") for _b, p, _d in calls),
                  str([p for _b, p, _d in calls]))
            check("collect 会把今天的状态读回来（已想你）",
                  collected["state"]["punch"]["punched"] is True,
                  str(collected["state"]["punch"]))
            check("生日靠 sub_type 认（date_type 恒为 0，qlkj 的判法永远认不出）",
                  any(item["kind"] == "birthday"
                      for item in collected["state"]["anniversaries"]["unset"]),
                  str(collected["state"]["anniversaries"]["unset"]))

            calls.clear()
            status, tasks = tree_daily("fake-token", watch_ads=False, attempts=3, sleep=0)
            check("爱情树：不需要浇水 → 跳过；需要晒太阳 → 真发",
                  any(t["task"] == "浇水" and t["status"] == "skipped" for t in tasks)
                  and any(t["task"] == "晒太阳" and t["status"] == "success" for t in tasks),
                  str(tasks))
            check("爱情树：施肥按「剩余 1 次」封顶（配置要 3 次也不硬发）",
                  len([t for t in tasks if t["task"].startswith("施肥 第")]) == 1, str(tasks))
            check("爱情树：状态读回来了（等级/爱心）",
                  status["level"] == 3 and status["hearts"] == 120, str(status))

            dangling = Path(tmp) / "broken.json"
            TRANSPORT = lambda *a, **k: (_ for _ in ()).throw(CheckinError("假网络错误"))
            try:
                collect("fake-token", path=dangling, now=now)
                raised = False
            except CheckinError:
                raised = True
            check("传输失败 → 抛 CheckinError（不吞成空数据）", raised)
            check("失败时不会写出半个状态文件", not dangling.exists())
    finally:
        TRANSPORT = original

    check("状态文件在**当前账号**目录内", str(state_path()).startswith(str(paths.ACCOUNT_DIR)),
          str(state_path()))
    check("配置默认值可 JSON 序列化", json.loads(json.dumps(CONFIG_DEFAULTS)) == CONFIG_DEFAULTS)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"checkin_lover 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--state" in args:
        print(describe())
        return 0
    if "--refresh" in args:
        result = collect()
    elif "--punch" in args:
        result = daily_round(punch=True)
    elif "--tree" in args:
        result = daily_round(punch=False, tree=True)
    else:
        print(__doc__)
        return 0
    for line in result["lines"]:
        print(line)
    for error in result["errors"]:
        print("✗", error)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
