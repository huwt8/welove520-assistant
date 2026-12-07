#!/usr/bin/env python3
"""账号探测：**一个 token → 这个号是谁、多少级、多少金币、几块地、多大仓库**。

为什么单独一个模块
------------------
`accounts.py` 必须保持**零网络依赖**：`paths.py` 在 import 时就要读账号表，
如果它顺带把 `lover_fetch`（进而 requests/urllib、凭证、节流）全拉起来，
任何一次「只想看看路径」的调用都会连带初始化网络栈。所以：

    accounts.py        账号表（谁、token、哪套库）—— 纯读写
    account_probe.py   探测（发一次只读 panorama）—— 唯一会联网的地方
    paths.py           按当前账号算路径 —— 只依赖 accounts

探测与「取最新数据」的区别
--------------------------
* **探测**：`save=False, record=False`，不落报文、不写库、不占采集配额 ——
  只回答「这个 token 还能用吗、是哪个号」。给「添加账号」和「切换前确认」用。
* **取最新数据**：走 `lover_fetch.fetch(save=True)` + 回写快照，是正式采集。

token 前缀 = `male_id`，所以**还没发包就知道该建哪个库**；探测只是把
昵称/等级/容量这些展示信息补齐，顺带确认 token 没失效（`result != 1` = 会话过期）。
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import accounts
import catalog
import lover_fetch


@dataclass
class AccountInfo:
    """一次 panorama 里能读到的账号画像（**只做展示**，不参与任何排产判定）。"""

    account_id: str = ""
    male_id: int = 0
    female_id: int = 0
    name: str = ""
    level: int = 0
    gold_coin: int = 0
    rainbow_coin: int = 0
    crops_capacity: int = 0
    goods_capacity: int = 0
    official_farm_id: int = 0
    fields_count: int = 0
    factories_count: int = 0
    animals_count: int = 0
    orders_count: int = 0
    head_url: str = ""
    op_time_ms: int = 0

    def as_profile(self) -> dict:
        """给 `accounts.update_profile()` 的白名单字段。"""
        return {
            "name": self.name,
            "level": self.level,
            "gold_coin": self.gold_coin,
            "rainbow_coin": self.rainbow_coin,
            "crops_capacity": self.crops_capacity,
            "goods_capacity": self.goods_capacity,
            "official_farm_id": self.official_farm_id,
            "fields_count": self.fields_count,
            "factories_count": self.factories_count,
            "animals_count": self.animals_count,
            "orders_count": self.orders_count,
            "head_url": self.head_url,
        }

    def describe(self) -> str:
        bits = [f"{self.name or '未命名'} Lv{self.level}",
                f"金币 {self.gold_coin}",
                f"农田 {self.fields_count}/{self.crops_capacity}",
                f"货仓 {self.goods_capacity}"]
        if self.orders_count:
            bits.append(f"订单 {self.orders_count}")
        if self.animals_count:
            bits.append(f"动物 {self.animals_count}")
        return " ｜ ".join(bits)


@dataclass
class ProbeResult:
    """探测结果：成功失败都返回（调用方决定是提示还是拦下）。"""

    ok: bool = False
    status: int = 0
    elapsed_ms: int = 0
    info: AccountInfo | None = None
    error: str = ""
    token_masked: str = ""
    account_id: str = ""
    result_code: Any = None
    extra: dict = field(default_factory=dict)

    def summary(self) -> str:
        if not self.ok:
            return f"✗ {self.error}"
        return f"✓ {self.info.describe() if self.info else '（没有解析出账号段）'}"


# --------------------------------------------------------------------------- 解析

def _int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def parse(doc: object) -> AccountInfo | None:
    """从 panorama 响应里取账号画像；没有 `msg_type=2` 段就返回 None。

    只认 `messages` 列表里的**第一段 msg_type=2**（`farm_base`）—— 这是服务端
    唯一的账号主段。字段名跟着实测报文走，不做猜测式兜底：
    字段消失了宁可少显示一行，也不能把别的字段误当等级。
    """
    if not isinstance(doc, dict):
        return None
    messages = doc.get("messages")
    if not isinstance(messages, list):
        return None
    base = next((m for m in messages
                 if isinstance(m, dict) and m.get("msg_type") == 2), None)
    if not base:
        return None
    male_id = _int(base.get("male_id"))
    info = AccountInfo(
        account_id=str(male_id) if male_id else "",
        male_id=male_id,
        female_id=_int(base.get("female_id")),
        name=str(base.get("name") or "").strip(),
        level=_int(base.get("level")),
        gold_coin=_int(base.get("gold_coin")),
        rainbow_coin=_int(base.get("rainbow_coin")),
        crops_capacity=_int(base.get("crops_capacity")),
        goods_capacity=_int(base.get("goods_capacity")),
        official_farm_id=_int(base.get("official_farm_id")),
        fields_count=len(base.get("fields") or []),
        factories_count=len(base.get("factories") or []),
        animals_count=sum(len(yard.get("animals") or [])
                          for yard in (base.get("yards") or [])
                          if isinstance(yard, dict)),
        head_url=str(base.get("male_head_url") or ""),
        op_time_ms=_int(base.get("op_time")),
    )
    # 订单段（msg_type=15）是独立的一段，不总在 base 里
    for message in messages:
        if isinstance(message, dict) and message.get("msg_type") == 15:
            orders = message.get("orders")
            if isinstance(orders, list):
                info.orders_count = len(orders)
            break
    return info


# --------------------------------------------------------------------------- 探测

def probe(token: str | None = None, fv: str | None = None,
          timeout: float = 15.0) -> ProbeResult:
    """发一次**只读** panorama，换回账号画像。

    **不落盘、不写库、不占采集配额**：`save=False, record=False`。
    网络异常/HTTP 非 200/token 失效都收进 `ProbeResult.error`，不向上抛 ——
    探测是「锦上添花」的功能，不该让添加账号这件事整个失败。
    """
    started = time.time()
    try:
        real_token = lover_fetch.credentials.resolve_token(token)
    except (SystemExit, Exception) as error:  # noqa: BLE001
        return ProbeResult(error=f"没有可用的 token：{error}")
    result = ProbeResult(token_masked=accounts.mask_token(real_token))
    try:
        fetched = lover_fetch.fetch(token=real_token, fv=fv, timeout=timeout,
                                    save=False, record=False)
    except Exception as error:  # noqa: BLE001 —— 网络层
        result.elapsed_ms = int((time.time() - started) * 1000)
        result.error = f"请求失败：{type(error).__name__}: {error}"
        return result

    result.status = fetched.status
    result.elapsed_ms = int((time.time() - started) * 1000)
    result.result_code = (fetched.extra or {}).get("result")
    if not fetched.ok:
        result.error = fetched.error or "请求失败"
        if fetched.status in (401, 403) or result.result_code not in (None, 1):
            result.error = ("token 可能已失效（服务端拒绝了这个会话）—— "
                            "在手机上重新登录后抓一次，再粘进来")
        return result

    info = parse(fetched.doc)
    if info is None:
        result.error = "响应里没有账号段（msg_type=2）—— token 能通，但报文不像 panorama"
        return result
    if not info.account_id:
        info.account_id = accounts.id_from_token(real_token)
    result.info = info
    result.account_id = info.account_id
    result.ok = True
    return result


def remember(info: AccountInfo | None) -> dict | None:
    """把画像写回账号表（昵称/等级/金币/容量/最后探测时间）。"""
    if info is None or not info.account_id:
        return None
    return accounts.update_profile(info.account_id, info.as_profile(), probe=True)


def probe_and_register(token: str, *, fv: str | None = None,
                       make_active: bool = True) -> ProbeResult:
    """添加账号：**先按 token 前缀建档，再探测补信息**。

    顺序不能反：探测要发包，发包前必须已经知道该往哪个库写；
    token 前缀是唯一可靠的「是谁」，所以建档在前、补信息在后。
    探测失败时账号仍然保留（token 已记下），只是列表里显示「未命名」。
    """
    token = accounts.normalize_token(token)
    aid = accounts.id_from_token(token)
    if not aid:
        return ProbeResult(error="认不出这个 token 的账号 id（应为 `<male_id>-<随机串>`）")
    accounts.upsert(aid, token=token, fv=fv, make_active=make_active)
    result = probe(token=token, fv=fv)
    if result.ok:
        remember(result.info)
    return result


def mark_synced(account_id: str, when: float | None = None) -> None:
    """正式取数成功后记一笔「最后同步时间」（界面上显示，不参与判定）。"""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when or time.time()))
    accounts.update_profile(account_id, {"last_sync_at": stamp})


# --------------------------------------------------------------------------- CLI

def main() -> int:
    import argparse

    catalog.get_catalog()          # 只是为了让名称解析可用（探测本身不用名字）
    parser = argparse.ArgumentParser(description="探测账号信息（只发一次只读 panorama）")
    parser.add_argument("--token", help="要探测的 access_token；省略则用当前账号")
    parser.add_argument("--fv", help="客户端版本号（默认取当前账号/内置值）")
    parser.add_argument("--register", action="store_true",
                        help="顺手把 token 建档（存在则更新）并回填账号信息")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    if args.register:
        try:
            target = args.token or lover_fetch.credentials.resolve_token()
        except (SystemExit, Exception) as error:  # noqa: BLE001
            print(f"✗ 没有可用的 token：{error}")
            return 1
        result = probe_and_register(target, fv=args.fv)
    else:
        result = probe(token=args.token, fv=args.fv)

    if args.json:
        payload = {
            "ok": result.ok, "error": result.error, "status": result.status,
            "elapsed_ms": result.elapsed_ms, "token": result.token_masked,
            "account_id": result.account_id,
            "info": asdict(result.info) if result.info else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(result.summary())
        if result.info:
            info = result.info
            print(f"  账号 {info.account_id or '—'}（male_id={info.male_id or '—'}）")
            print(f"  农田 {info.fields_count} 块 / 容量 {info.crops_capacity} ｜ "
                  f"工厂 {info.factories_count} 座 ｜ 动物 {info.animals_count} 只")
            print(f"  货仓容量 {info.goods_capacity} ｜ 钻石 {info.rainbow_coin} ｜ "
                  f"订单 {info.orders_count} 单")
    return 0 if result.ok else 1


# --------------------------------------------------------------------------- 自检

def _sample_doc() -> dict:
    """一段最小 panorama（只保留探测要用的字段）。"""
    return {"result": 1, "messages": [
        {"msg_type": 2, "male_id": 703687000000001, "female_id": 703688000000004,
         "name": "狂吃不胖没办法和种太阳", "level": 70, "gold_coin": 72950,
         "rainbow_coin": 81, "crops_capacity": 600, "goods_capacity": 600,
         "official_farm_id": 985100000000002, "op_time": 1792371013073,
         "male_head_url": "https://example/head.png",
         "fields": [{"id": 1}, {"id": 2}, {"id": 3}],
         "factories": [{"id": 11}, {"id": 12}],
         "yards": [{"id": 21, "animals": [{"id": 1}, {"id": 2}]},
                   {"id": 22, "animals": [{"id": 3}]}]},
        {"msg_type": 15, "orders": [{"order_id": 1}, {"order_id": 2}]},
    ]}


def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    info = parse(_sample_doc())
    check("解析出账号段", info is not None)
    if info:
        check("账号 id 取 male_id（与 token 前缀同一口径）",
              info.account_id == "703687000000001"
              and accounts.id_from_token("<ACCESS_TOKEN>") == info.account_id,
              info.account_id)
        check("昵称/等级/金币/容量都对得上",
              info.name.startswith("狂吃不胖") and info.level == 70
              and info.gold_coin == 72950 and info.crops_capacity == 600
              and info.goods_capacity == 600, info.describe())
        check("农田/工厂/动物按列表长度数（不猜配置）",
              info.fields_count == 3 and info.factories_count == 2
              and info.animals_count == 3,
              f"{info.fields_count}/{info.factories_count}/{info.animals_count}")
        check("订单数取 msg_type=15 段", info.orders_count == 2, str(info.orders_count))
        check("画像只带白名单字段（不会把 token 带出去）",
              "token" not in info.as_profile()
              and set(info.as_profile()) <= set(accounts.PROFILE_FIELDS),
              str(sorted(info.as_profile())))
        check("人话摘要包含关键信息",
              "Lv70" in info.describe() and "金币" in info.describe(), info.describe())

    check("缺 msg_type=2 时返回 None（不瞎猜）", parse({"messages": [{"msg_type": 3}]}) is None)
    check("不是 dict / 没有 messages 也不崩",
          parse(None) is None and parse({}) is None and parse({"messages": 5}) is None)
    check("字段缺失时按 0 处理（不抛异常）",
          (parse({"messages": [{"msg_type": 2, "male_id": 12345678}]}) or AccountInfo()).level == 0)
    check("认不出的 token 不建档",
          probe_and_register("not-a-token").ok is False)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"account_probe 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
