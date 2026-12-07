#!/usr/bin/env python3
"""界面开关的持久化 —— 让「自动收获 / 自动跑订单 / 热更新 / 确认弹窗」这些开关**记住上次的选择**。

为什么单独一个文件而不是塞进游戏库（`data/accounts/<id>/lover.sqlite3`）
--------------------------------------------------------------------
* 游戏库是**服务端状态的镜像**（快照、订单板、仓库…），随时可能被整库替换 / 回滚；
  界面偏好跟着一起被换掉就莫名其妙了。
* 这些开关只影响「本机这台电脑上**这个账号的**界面怎么跑」：`data/accounts/<id>/ui_prefs.json`。
  两个号同时开着，A 号关掉「自动跑订单」不会顺手把 B 号的也关掉。
* 纯 JSON、人可读，出问题删掉即回到默认值。

迁移
----
老版本把开关存在**全局**的 `config/ui_prefs.json`。第一次按账号读时，如果账号目录里
还没有这份文件，就直接复制过去，再把全局那份改名成 `ui_prefs.json.migrated` ——
于是每个号从「上次的开关状态」开始，之后各改各的，互不影响。

写盘策略
--------
* 读：文件不存在 / 坏 JSON / 值类型不对 → 一律回落到 `DEFAULTS`（**绝不因为一个开关把程序挡住**）。
* 写：整体重写（先写 `.tmp` 再 `replace`，避免断电留下半个文件）。
* 只认 `DEFAULTS` 里有的键（别把界面随手塞的东西也写进去）。

命令行
------
    python ui_prefs.py                # 看当前偏好
    python ui_prefs.py --set auto_orders=1
    python ui_prefs.py --reset        # 回到默认值
    python ui_prefs.py --selftest
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import paths

#: 界面偏好的落盘位置（**按账号**：`data/accounts/<id>/ui_prefs.json`）
PREFS_PATH: Path = paths.UI_PREFS_PATH

#: 老版本的全局偏好（一次性迁移来源）
LEGACY_PREFS_PATH: Path = paths.LEGACY_UI_PREFS_PATH

#: 默认值 —— 也是**唯一合法键表**（不在这里的键不会落盘）
#: * `auto_harvest` 开：纯收益且失败有退避，默认开着最省心；
#: * `auto_factory` 开：工厂成品完工就收进仓库（**纯收益、不花任何资源**），
#:   和农田自动收获同一个道理，默认开着最省心；仓库放不下时自动退避、不硬打；
#: * `auto_orders` **关**：提交会真扣仓库里的货，必须用户自己点开；
#: * `auto_feed` **关**：会自动喂动物、缺饲料还去饲料厂排产（花饲料与原料），
#:   等同于替用户决定「这些小麦玉米拿去喂鸡」，所以必须自己点开；
#: * `auto_restock` **关**：低于下限就排产/补种（花原料与金币），必须自己点开；
#: * `auto_sell` **关**：高于上限就卖掉（卖东西不可逆），必须自己点开；
#: * `auto_checkin` 开：每天一条 `daily/miss`（想你）—— 纯收益、不花资源、一天只发一次，
#:   走小程序链路（mp），与农场发包互不影响；
#: * `auto_nest` 开：鸟巢每 30 分钟拉一次 `nestlist` 并把有存量的巢收掉 ——
#:   纯收益（`collect` 不花任何货币）、一轮最多 1 条读 + N 条写，节奏由
#:   `lover_lanes` 的 `time_driven` 通道控住（30 分钟一轮、每天 50 轮上限）；
#: * `auto_market` 开：市场到服务端给的刷新点（`next_refresh_time`）后拉一次货架，
#:   按 `market_watch.json` 名单买。**默认开**的理由与「订单/喂养」不同：名单本身
#:   就是用户的显式授权（空名单 = 一格都不买），再叠 `min_gold_keep` 余额下限 +
#:   「读不到余额就不买」两道闸；没加过名单的号，这条通道一个金币都不会花；
#: * `auto_npc` 开：小动物订单每 10 分钟扫一轮 —— 名单里的单完成（**不花彩虹币**，
#:   `rainbow_coin` 恒为 0、缺货本地拦下）、名单外的单取消腾槽。默认开的理由同市场：
#:   名单是显式授权（空名单 = 一单都不动），而且只动**已到场**的单
#:   （`appear_left_time > 0` 时服务端回 20095）；一轮最多 1 条读 + N 条写；
#: * `auto_train` 开：火车每 10 分钟扫一轮 —— 可领的车厢领奖（纯收益）、
#:   未装满的车厢按库存装箱（消耗仓库的货换经验/金币）、车厢缺什么就排产。
#:   默认开的理由：领奖是纯收益；装箱本来就是火车玩法的唯一目的，车厢需求是服务端
#:   给的固定任务；而「领过奖的列车本轮不再装箱」+「缺货本地拦下」+「rainbow_coin
#:   恒为 0」三道闸保证不会发错请求、不会花彩虹币。担心稀有货被装走时，在火车页
#:   把 `train_watch.json` 的名单填上（空名单 = 不限种类）；
#: * `auto_panda` 开：熊猫侦探社每 10 分钟看一次「醒了没」—— 醒了就按名单目标
#:   `panda/find`，再 `panda/buy` 买**数量最多**那档。默认开的理由同市场/小动物：
#:   名单是显式授权（**空名单 = 什么都不找**，目标要人点一下「设为要找的物品」），
#:   叠加 `max_coin` 限价 + 金币余额不足不买 + **永不自动雇佣**（彩虹币只走手动按钮）。
#:   买完小熊猫要睡 2 小时，所以一天最多也就 12 轮；
#: * `auto_giftbox` 开：场上有免费宝箱就开（`giftbox/open` 带 `rainbow_coin=0`）——
#:   纯收益、不花任何资源；**要花彩虹币的箱子一律不碰**（连尝试请求都不发），
#:   判据（`msg_type=2.gift_box`）每次取数都会刷新，本地 0 发包就判得出；
#: * `auto_ad` **关**：自动领「随机奖励 / 体力」两类广告奖励。领奖本身是纯收益，
#:   但实测服务端不校验 `play_id` —— 这条通道本质是「跳过广告直接领奖」，
#:   次数与奖励仍在服务端留痕，有平台风险，所以必须由用户自己在打卡页点开；
#: * `tick_sync` 开：本地推算到点 → 就地重画（零发包），只在真该对齐时才取数；
#: * `auto_refresh` 开：数据库一变就把界面就地刷一遍；
#: * `confirm_actions` 开：写操作发送前先看预演（安全默认）。
DEFAULTS: dict[str, Any] = {
    # 自动化**总开关**（顶部「停止/启动自动化」按钮）：默认开 = 一切照旧，
    # 各通道按各自页上的开关跑；关了以后**所有通道**都不再起新一轮，
    # 分开关保持原样（恢复后原样生效）。按账号记住。
    "auto_master": True,
    "auto_harvest": True,
    "auto_factory": True,
    "auto_orders": False,
    "auto_feed": False,
    "auto_restock": False,
    "auto_sell": False,
    "auto_checkin": True,
    "auto_nest": True,
    "auto_market": True,
    "auto_npc": True,
    "auto_train": True,
    "auto_panda": True,
    # 蜂箱 / 鱼饵垂钓（2026-10-31 修）：这两个开关**以前不在 DEFAULTS 里** ——
    # `save()` 只认 DEFAULTS 里的键，于是页面上勾了也写不进文件，重启就回到默认，
    # 表现为「自动垂钓不能保存配置」。现在补进键表并给默认值：
    # * `auto_hive` 开：满箱（100 蜜）才收，纯收益；箱满蜜蜂就停工；
    # * `auto_fishery` 开：钓 + 收 + 排诱饵，判据全读服务端（`left_time` / `fish_count`），
    #   诱饵不够 / 周期没到 / 槽位被占都会本地拦下；不想让它动就在鱼饵垂钓页关掉，
    #   关掉之后**记住**这个选择（这次就是修这个）。
    "auto_hive": True,
    "auto_fishery": True,
    # 神秘商店（2026-10-31 新增）：**默认开** —— 每天 20:00 刷新后按名单 + 扭蛋券保底
    # 自动兑换；默认保底（彩券 5 / 水晶 5）保证不会一开就把货币清空。
    # 三条本地闸：`buy_count_left=0` 不换、货币不够不换、低于保底不换扭蛋券。
    "auto_secret_shop": True,
    # 农场宝箱（2026-11-19 新增）：**默认开** —— 只开 `cost_rainbow_coin=0` 的免费箱，
    # 一碰到要花彩虹币的立刻停（`auto_open` 里连尝试请求都不发）。纯收益、不花任何资源，
    # 与农田自动收获同一个道理，默认开着最省心。场上有没有箱子本地就判得出
    # （`checkin_state.json` 的 `farm_giftbox.box`，每次取数都会刷新），
    # 所以探针一看到免费箱就开，开完自己转 idle，不会空转。
    "auto_giftbox": True,
    # 广告奖励（2026-11-19 新增）：**默认关** —— 虽然领奖本身是纯收益，但实测服务端
    # **不校验 `play_id`**，这条通道等于「跳过广告直接领奖」；次数与奖励仍在服务端留痕，
    # 不是零风险（`farm_ad_reward` 的 notes 里写明了）。这种「可能有平台风险」的开关
    # 不能让用户默认背上，必须是本人在打卡页主动点开才算授权。
    "auto_ad": False,
    "tick_sync": True,
    "auto_refresh": True,
    "confirm_actions": True,
    # 左侧导航宽度（像素）。`0` = 自适应到最长的一行（2026-10-20：导航从固定 190 改成
    # 可拖动，拖过之后把宽度记下来，下次打开还是那么宽）。
    "nav_width": 0,
}

#: 每个键的类型（读盘时按它校正，防止手改 JSON 把 `"0"` 当 False 用错）
KINDS: dict[str, type] = {key: bool for key in DEFAULTS}
KINDS["nav_width"] = int


#: 数值型偏好的上下限（导航再窄就看不见字、再宽就挤掉内容区）
NAV_WIDTH_LIMITS = (0, 560)


def _coerce(key: str, value: object) -> Any:
    """把 JSON 里的值校正成期望类型；校正不了就返回 `None`（由调用方回落默认）。"""
    if key == "nav_width":
        try:
            number = int(value)              # type: ignore[call-overload]
        except (TypeError, ValueError):
            return None
        low, high = NAV_WIDTH_LIMITS
        return max(low, min(high, number))    # 手改成 9999 / -5 都能收敛回可用值
    kind = KINDS.get(key, bool)
    if kind is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("1", "true", "yes", "on", "开"):
                return True
            if text in ("0", "false", "no", "off", "关"):
                return False
        return None
    try:
        return kind(value)  # type: ignore[call-arg]
    except (TypeError, ValueError):
        return None


def migrate_legacy(target: str | Path | None = None,
                   legacy: str | Path | None = None, *,
                   retire: bool = True) -> bool:
    """把老版本的**全局**开关复制给**一个**账号（目标已有文件就不动）。

    `retire=True` 时复制成功后把全局那份改名成 `ui_prefs.json.migrated`，
    表示「迁移已经做过」。批量迁移（`migrate_all`）会传 `False`，由它统一收尾。

    返回是否真的复制了。任何 IO 失败都吞掉（一个开关没继承，不该挡住启动）。
    """
    dst = Path(target) if target is not None else PREFS_PATH
    src = Path(legacy) if legacy is not None else LEGACY_PREFS_PATH
    try:
        if dst.resolve() == src.resolve():
            return False          # 同一个文件（老版本就是写在账号目录里）
    except OSError:
        pass
    if dst.exists() or not src.is_file():
        return False
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError:
        return False
    if retire:
        try:
            src.replace(src.with_suffix(".json.migrated"))
        except OSError:
            pass                  # 多开时另一个进程已经改过名：无所谓，内容一样
    return dst.exists()


def migrate_all(targets: list[str | Path] | None = None,
                legacy: str | Path | None = None) -> list[str]:
    """把全局开关**一次复制给所有已登记账号**，成功后全局文件改名。

    为什么是「一次迁全部」而不是「谁启动迁谁」：两个号同时开时，先启动的那个
    补完自己就把全局文件改走了，后启动的只能拿到默认值 —— 同一个旧设置，两个号
    一个继承一个不继承。这里一次遍历全部账号，多开时谁先跑都得到同样结果。

    `targets` 只给自检用（默认按 `accounts.json` 的账号列表算）。
    """
    src = Path(legacy) if legacy is not None else LEGACY_PREFS_PATH
    if not src.is_file():
        return []
    if targets is None:
        import accounts as accounts_mod          # 延迟导入：ui_prefs ← paths ← accounts

        wanted: list[Path] = []
        for aid in accounts_mod.accounts():      # `{id: 记录}`，按 id 排序
            aid = str(aid or "").strip()
            if aid:
                wanted.append(accounts_mod.dir_of(aid) / "ui_prefs.json")
    else:
        wanted = [Path(item) for item in targets]
    done = [str(dst) for dst in wanted if migrate_legacy(dst, src, retire=False)]
    # 所有账号都有了自己那份 → 全局文件退休（新建的号不再被旧开关带偏）
    if wanted and all(dst.exists() for dst in wanted):
        try:
            src.replace(src.with_suffix(".json.migrated"))
        except OSError:
            pass
    return done


def load(path: str | Path | None = None) -> dict[str, Any]:
    """读偏好 → **必定是完整字典**（缺的键用默认值补齐）。"""
    target = Path(path) if path is not None else PREFS_PATH
    prefs = dict(DEFAULTS)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return prefs
    if not isinstance(raw, dict):
        return prefs
    for key in DEFAULTS:
        if key in raw:
            value = _coerce(key, raw[key])
            if value is not None:
                prefs[key] = value
    return prefs


def save(patch: dict[str, Any] | None = None,
         path: str | Path | None = None) -> dict[str, Any]:
    """合并写偏好（只写已知键）→ 返回写后的完整字典。

    写盘失败**不抛**（返回内存里的值就好）：一个开关没记住，
    不该让正在跑的自动化中断。
    """
    target = Path(path) if path is not None else PREFS_PATH
    prefs = load(target)
    for key, value in (patch or {}).items():
        if key not in DEFAULTS:
            continue
        fixed = _coerce(key, value)
        if fixed is not None:
            prefs[key] = fixed
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(prefix=".ui_prefs.", suffix=".tmp",
                                       dir=str(target.parent))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(prefs, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
        except Exception:  # noqa: BLE001 —— 落盘失败就清理临时文件，别留垃圾
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001
        pass
    return prefs


def reset(path: str | Path | None = None) -> dict[str, Any]:
    """回到默认值（写盘）。"""
    return save(dict(DEFAULTS), path)


def describe(path: str | Path | None = None) -> str:
    """人话摘要（`--dump` / 排查用）。"""
    prefs = load(path)
    mark = {True: "开", False: "关"}
    return " ｜ ".join(f"{key}={mark.get(prefs[key], prefs[key])}" for key in DEFAULTS)


# ============================================================================
# 自检
# ============================================================================

def selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "sub" / "ui_prefs.json"
        check("文件不存在时给出完整默认值", load(target) == DEFAULTS, str(load(target)))
        check("默认里「自动跑订单」是关的（不偷偷扣货）", DEFAULTS["auto_orders"] is False)
        check("默认里「工厂自动收完工」是开的（纯收益，和农田自动收获一致）",
              DEFAULTS["auto_factory"] is True)
        check("默认里「自动喂养」是关的（不偷偷花饲料/原料）", DEFAULTS["auto_feed"] is False)
        check("默认里「自动补货 / 自动出售」是关的（一个花原料、一个卖库存）",
              DEFAULTS["auto_restock"] is False and DEFAULTS["auto_sell"] is False)
        check("默认里「每天自动想你」是开的（一天一条写请求、纯收益）",
              DEFAULTS["auto_checkin"] is True)
        # 2026-10-31 用户反馈「自动垂钓功能选项不能保存配置」：根因是这两个键**不在
        # DEFAULTS 里**，save() 直接丢掉（只写已知键）→ 重启回默认。这里钉住键表。
        check("键表里有「自动收蜂糖 / 自动垂钓」（漏一个就写不进文件）",
              "auto_hive" in DEFAULTS and "auto_fishery" in DEFAULTS,
              str(sorted(DEFAULTS)))
        check("「自动垂钓」勾上之后真的落盘、能读回",
              save({"auto_fishery": False}, Path(tmp) / "fish.json")["auto_fishery"] is False
              and load(Path(tmp) / "fish.json")["auto_fishery"] is False)

        saved = save({"auto_orders": True}, target)
        check("写入后能读回", load(target)["auto_orders"] is True, str(saved))
        check("只写一个键不影响其它键", load(target)["auto_harvest"] is True)

        save({"auto_harvest": False}, target)
        check("再次写入是合并而不是覆盖", load(target)["auto_orders"] is True
              and load(target)["auto_harvest"] is False, str(load(target)))

        check("未知键不会落盘", "bogus" not in save({"bogus": 1}, target))
        check("字符串 '0' 校正成 False",
              save({"confirm_actions": "0"}, target)["confirm_actions"] is False)
        check("字符串 '关' 校正成 False",
              save({"tick_sync": "关"}, target)["tick_sync"] is False)

        target.write_text("{ 这不是 JSON", encoding="utf-8")
        check("坏 JSON 回落默认值（不抛）", load(target) == DEFAULTS, str(load(target)))

        target.write_text("[1, 2, 3]", encoding="utf-8")
        check("顶层不是对象也回落默认值", load(target) == DEFAULTS)

        reset(target)
        check("重置回到默认值", load(target) == DEFAULTS)
        check("默认值都可 JSON 序列化",
              json.loads(json.dumps(DEFAULTS)) == DEFAULTS)
        check("摘要文案带中文开关", "开" in describe(target) or "关" in describe(target),
              describe(target))
        check("落盘位置在**当前账号**目录内（不是 config/）",
              str(PREFS_PATH).startswith(str(paths.ACCOUNT_DIR))
              and "accounts" in str(PREFS_PATH), str(PREFS_PATH))

        # ---- 按账号隔离：两个号各一份文件，互不覆盖 ----
        a = Path(tmp) / "acc_a" / "ui_prefs.json"
        b = Path(tmp) / "acc_b" / "ui_prefs.json"
        save({"auto_orders": True, "auto_sell": True}, a)
        save({"auto_orders": False}, b)
        check("A 号开「自动跑订单」不影响 B 号",
              load(a)["auto_orders"] is True and load(b)["auto_orders"] is False,
              f"{load(a)['auto_orders']} / {load(b)['auto_orders']}")
        check("B 号只写了一个键，其它开关仍是默认值",
              load(b)["auto_sell"] is False and load(b)["auto_harvest"] is True,
              str(load(b)))

        # ---- 迁移：老版本全局文件 → 每个账号一份（一次性）----
        legacy = Path(tmp) / "config" / "ui_prefs.json"
        save({"auto_orders": True, "auto_harvest": False}, legacy)
        dst_c = Path(tmp) / "acc_c" / "ui_prefs.json"
        check("迁移前：账号目录没有文件", not dst_c.exists())
        check("迁移成功（返回 True，内容继承老设置）",
              migrate_legacy(dst_c, legacy) is True
              and load(dst_c)["auto_orders"] is True
              and load(dst_c)["auto_harvest"] is False, str(load(dst_c)))
        check("迁移后全局文件改名为 .migrated（新号不再继承旧设置）",
              not legacy.exists() and (legacy.parent / "ui_prefs.json.migrated").is_file(),
              str(sorted(p.name for p in legacy.parent.iterdir())))
        check("再迁移一次是无操作（不会覆盖账号已经调过的开关）",
              migrate_legacy(dst_c, legacy) is False)
        save({"auto_orders": False}, dst_c)
        check("账号之后改的开关不会被迁移回老值", load(dst_c)["auto_orders"] is False)

        # 已有账号文件时，绝不覆盖
        legacy2 = Path(tmp) / "config2" / "ui_prefs.json"
        save({"auto_sell": True}, legacy2)
        dst_d = Path(tmp) / "acc_d" / "ui_prefs.json"
        save({"auto_sell": False}, dst_d)
        check("账号已有偏好 → 迁移不覆盖", migrate_legacy(dst_d, legacy2) is False
              and load(dst_d)["auto_sell"] is False, str(load(dst_d)))
        check("不覆盖时也不动全局文件（留着给别的号）", legacy2.is_file())

        # ---- 批量迁移：多开时「先启动的那个把源改走」不再让第二个号落空 ----
        legacy3 = Path(tmp) / "config3" / "ui_prefs.json"
        save({"auto_feed": True, "auto_orders": True}, legacy3)
        t1 = Path(tmp) / "acc_e" / "ui_prefs.json"
        t2 = Path(tmp) / "acc_f" / "ui_prefs.json"
        done = migrate_all([t1, t2], legacy3)
        check("一次迁全部账号（两个都拿到旧设置，不会一个继承一个落空）",
              len(done) == 2 and t1.is_file() and t2.is_file()
              and load(t1)["auto_feed"] is True and load(t2)["auto_orders"] is True,
              f"done={len(done)} t1={t1.is_file()} t2={t2.is_file()}")
        check("批量迁移完成后全局文件改名（新号从默认值开始）",
              not legacy3.exists()
              and (legacy3.parent / "ui_prefs.json.migrated").is_file())
        check("再跑一次批量迁移：什么都不做",
              migrate_all([t1, t2], legacy3) == [])
        save({"auto_feed": False}, t1)
        check("迁移之后两个号各改各的（A 关掉不影响 B）",
              load(t1)["auto_feed"] is False and load(t2)["auto_feed"] is True,
              f"{load(t1)['auto_feed']} / {load(t2)['auto_feed']}")

        # ---- 数值型偏好：左侧导航宽度（2026-10-20 导航改成可拖动）----
        num = Path(tmp) / "nav" / "ui_prefs.json"
        check("默认导航宽度是 0（0 = 自适应到最长的一行，不是「拖到 0 宽」）",
              DEFAULTS["nav_width"] == 0, str(DEFAULTS["nav_width"]))
        check("导航宽度存得进、读得回（int 没被当成 bool）",
              save({"nav_width": 240}, num)["nav_width"] == 240
              and load(num)["nav_width"] == 240, str(load(num)["nav_width"]))
        check("导航宽度超上限收敛到 560",
              save({"nav_width": 9999}, num)["nav_width"] == 560,
              str(load(num)["nav_width"]))
        check("导航宽度为负收敛到 0（= 自适应）",
              save({"nav_width": -5}, num)["nav_width"] == 0, str(load(num)["nav_width"]))
        check("导航宽度写成乱码 → 保持原值，不把文件搞坏",
              save({"nav_width": "很宽"}, num)["nav_width"] == 0, str(load(num)))
        check("手改 JSON 成字符串数字也能读（'260' → 260）",
              (num.write_text('{"nav_width": "260"}', encoding="utf-8"),
               load(num)["nav_width"])[1] == 260)

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"ui_prefs 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--selftest" in args:
        return selftest()
    if "--reset" in args:
        print("已重置为默认值：", describe())
        reset()
        return 0
    if "--set" in args:
        index = args.index("--set")
        pairs = args[index + 1:]
        patch: dict[str, Any] = {}
        for pair in pairs:
            if "=" in pair:
                key, value = pair.split("=", 1)
                patch[key.strip()] = value.strip()
        save(patch)
    print("偏好文件：", PREFS_PATH)
    for key in DEFAULTS:
        print(f"  {key:18s} = {load()[key]}")
    return 0


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())
