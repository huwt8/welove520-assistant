#!/usr/bin/env python3
"""恋人空间 —— **采集节流器**：决定「现在能不能再取一次最新数据」，并留痕。

为什么必须有一个
================
「取最新数据」= `POST /v1/game/farm/panorama`，是**唯一**会被反复发的只读接口。
本地计时（`lover_tick.py`）可以让看板秒级更新，但一旦到期就各自去发包，很容易变成
「几秒一次」的机器节奏 —— 那正是风控最敏感的东西。所以这里把频率统一管起来：

* **最短间隔**：自动刷新 60s、启动同步 300s、手动点按钮 30s —— 都再乘 ±20% 抖动，
  不做「整点整分」的规律发包；
* **硬配额**：每小时 ≤60 次（24 小时 ≤1440 次只是数学兜底，实际由小时闸门先拦）；
* **重复抑制**：快照比 45 秒还新就拒绝（连点按钮合并成一次，不重复问服务端）；
* **失败退避**：连续失败按 120s × 2^(n-1) 退避，上限 30 分钟（服务端异常时自动收敛）；
* **安静时段**（可选配置）：例如 02:00–06:00 不做自动刷新；
* **全程留痕**：每次真发的尝试都写 `fetch_log`（`lover_db` v7），含 `reason` / `waited_ms` /
  `ok`；节流器下一次就是读它算「10 分钟内取过几次」。拒绝**不写**（否则会把配额自己吃光）。

口径一句话：**只有这里说「可以」，才允许调用 `lover_fetch.fetch()`**。

命令清单
--------
    python lover_pace.py --status                     # 现在能不能取？还差多久？今日还剩多少配额
    python lover_pace.py --check --reason auto        # 单问一次（auto / startup / manual / script）
    python lover_pace.py --check --force --reason manual
    python lover_pace.py --log 20                     # 最近 20 次采集尝试（等同 --fetch-log）
    python lover_pace.py --selftest                   # 离线自检（不发包）
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
DEFAULT_DB = paths.DB_PATH

# 采集原因（也是 fetch_log.reason 的取值；看历史时一眼能看出是谁触发的）
REASON_AUTO = "auto-due"        # 本地计时到期 → 自动取一次
REASON_STARTUP = "startup"      # 看板启动自动同步
REASON_MANUAL = "manual"        # 用户点「⟳ 获取最新数据」
REASON_SCRIPT = "script"        # 脚本 --refresh（人工意图，但比手点按钮宽松一点点）
REASON_TIMER = "timer"          # 兜底定时（没有任何到期事件时的低频对齐）
REASONS = (REASON_AUTO, REASON_STARTUP, REASON_MANUAL, REASON_SCRIPT, REASON_TIMER)


@dataclass(frozen=True)
class Policy:
    """节流策略（数值都在这里有注释，改参数先看理由）。"""

    auto_min_interval_ms: int = 60_000          # 到期驱动的自动刷新：最少隔 1 分钟
    startup_min_interval_ms: int = 300_000     # 启动同步：最少隔 5 分钟（防反复重启刷）
    manual_min_interval_ms: int = 30_000       # 手点按钮：最少隔 30 秒（够挡连点，不碍手用）
    script_min_interval_ms: int = 60_000       # 脚本 --refresh：最少隔 1 分钟
    timer_min_interval_ms: int = 600_000       # 兜底定时：10 分钟一次
                                               # （没有任何到期事件时的低频对齐：游戏里种的/别处收的
                                               #   只能靠它发现。10 分钟 = 6 次/小时，远在 60 次墙内）
    min_snapshot_age_ms: int = 45_000          # 快照比这还新 → 直接拒绝（合并连点）
                                               # 比自动间隔（60s）小一点，抖动到 48s 时不会被误挡
    max_per_hour: int = 60                     # 硬配额：1 小时最多 60 次（≈1 分钟一次）
    max_per_day: int = 60 * 24                 # 硬配额：24 小时最多 1440 次（= 60×24，数学兜底）
    jitter_ratio: float = 0.2                  # 间隔抖动 ±20%，避免规律节奏
    backoff_base_ms: int = 120_000             # 失败退避基数：120s × 2^(n-1)
    backoff_max_ms: int = 1_800_000            # 退避上限 30 分钟
    quiet_hours: tuple[int, int] | None = None  # 例 (2, 6) → 02:00–06:00 不做**自动**刷新

    def interval_for(self, reason: str) -> int:
        return {
            REASON_AUTO: self.auto_min_interval_ms,
            REASON_STARTUP: self.startup_min_interval_ms,
            REASON_MANUAL: self.manual_min_interval_ms,
            REASON_SCRIPT: self.script_min_interval_ms,
            REASON_TIMER: self.timer_min_interval_ms,
        }.get(reason, self.auto_min_interval_ms)


DEFAULT_POLICY = Policy()

# 拒绝码（自检与界面文案都按它判）
CODE_OK = "ok"
CODE_TOO_SOON = "too_soon"
CODE_SNAPSHOT_FRESH = "snapshot_fresh"
CODE_QUOTA_HOUR = "quota_hour"
CODE_QUOTA_DAY = "quota_day"
CODE_QUOTA_BUDGET = "quota_budget"
CODE_BACKOFF = "backoff"
CODE_QUIET = "quiet"
CODE_NO_DB = "no_db"


@dataclass
class Decision:
    """一次「能不能取」的裁决。"""

    allowed: bool
    code: str
    message: str
    reason: str
    wait_ms: int = 0                     # 还要等多久（不允许时才有意义）
    min_interval_ms: int = 0             # 本次生效的间隔（已含抖动）
    since_last_ms: int | None = None      # 距上一次真发的间隔
    snapshot_age_ms: int | None = None
    stats: dict = field(default_factory=dict)

    def describe(self) -> str:
        if self.allowed:
            return f"✓ 允许采集（{self.reason}）：{self.message}"
        return f"✗ 暂不采集（{self.reason}）：{self.message}"

    def as_dict(self) -> dict:
        return asdict(self)


# ============================================================================
# 一、抖动与退避（确定性，便于自检）
# ============================================================================

def _lcg(seed: int) -> float:
    """确定性伪随机 → [0, 1)。用它做抖动，自检才能复现。"""
    value = (int(seed) * 6364136223846793005 + 1442695040888963407) & ((1 << 64) - 1)
    return ((value >> 11) % (1 << 53)) / float(1 << 53)


def jittered_interval(base_ms: int, ratio: float, *, seed: int) -> int:
    """给间隔加 ±ratio 的抖动（同一 seed 结果一致）。"""
    if base_ms <= 0 or ratio <= 0:
        return max(1, int(base_ms))
    factor = 1.0 + (ratio * (2 * _lcg(seed) - 1))
    return max(1, int(base_ms * factor))


def backoff_ms(fail_streak: int, policy: Policy) -> int:
    """连续失败 n 次的退避时长（n<=0 → 0）。"""
    if fail_streak <= 0:
        return 0
    wait = policy.backoff_base_ms * (2 ** max(0, min(fail_streak, 10) - 1))
    return int(min(wait, policy.backoff_max_ms))


HOUR_WINDOW_MS = 3_600_000
DAY_WINDOW_MS = 86_400_000


def budget_gap_ms(facts: dict, now_ms: int, policy: Policy) -> int:
    """**额度预算**：按「本小时剩余额度 / 本小时剩余时间」算这次采集至少该隔多久。

    历史（2026-10-17）：配额是 60 次/24 小时、自动刷新实际 4.7 分钟一次，
    结果 **10:12–17:16 七个小时就把全天额度打光**，剩下 17 小时一次取不到 ——
    快照停在 17:16，界面就再也判断不出作物成熟，看起来像「农田不能收获了」。

    口径变更（2026-10-19）：配额从「24h 60 次」改成「**每小时 60 次**」，
    预算窗口也跟着从 24 小时收到 1 小时 —— 否则分母还是 24 小时，
    算出来的 gap 会是 60 秒，等于没有预算。规则不变：
    * 额度宽裕（整点刚过）：gap ≈ 60 秒，正好是「一分钟一次」的自然节奏；
    * 额度紧张（本小时只剩几次）：gap 拉长到几分钟，自动路径别再抢，
      把有限的次数留给「用户手点」和真正需要对齐的时刻；
      —— 而且小时窗口会自己回血（最多等半小时），不会像日配额那样「后半天断粮」。
    """
    counts = facts.get("counts") or {}
    used = int(counts.get("hour1") or 0)
    remaining = policy.max_per_hour - used
    if remaining <= 0:
        return 0                     # 没额度了：交给硬配额报错，文案更准
    oldest = facts.get("oldest_hour_ms")
    if not oldest:
        return 0                     # 拿不到窗口起点 → 不额外限制（首次运行）
    window_left = int(oldest) + HOUR_WINDOW_MS - now_ms
    if window_left <= 0:
        return 0                     # 窗口已滑完，额度即将回血
    return max(0, int(window_left / remaining))


def in_quiet_hours(now_ms: int, window: tuple[int, int] | None) -> bool:
    """是否落在安静时段（支持跨零点，如 (22, 6)）。"""
    if not window:
        return False
    start, end = int(window[0]) % 24, int(window[1]) % 24
    hour = time.localtime(int(now_ms) / 1000).tm_hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end          # 跨零点


# ============================================================================
# 二、裁决
# ============================================================================

def _load_stats(store, now_ms: int) -> dict:
    """从库里取节流要用的全部事实（最近一次真发、各窗口次数、失败连击、快照龄）。"""
    if store is None:
        return {}
    summary = store.fetch_summary(now_ms=now_ms)
    snap = store.current_snapshot() or {}
    taken = int(snap.get("taken_ms") or 0)
    return {
        "last_attempt_ms": summary.get("last_attempt_ms"),
        "last_ok_ms": summary.get("last_ok_ms"),
        "counts": summary.get("counts") or {},
        "oldest_hour_ms": summary.get("oldest_hour_ms"),
        "oldest_day_ms": summary.get("oldest_day_ms"),
        "fail_streak": int(summary.get("fail_streak") or 0),
        "snapshot_id": snap.get("id"),
        "snapshot_taken_ms": taken or None,
        "snapshot_age_ms": (max(0, now_ms - taken) if taken else None),
    }


def decide(store, *, reason: str = REASON_AUTO, now_ms: int | None = None,
           policy: Policy | None = None, force: bool = False,
           stats: dict | None = None) -> Decision:
    """**唯一的裁决入口**：能不能现在发一次 panorama。

    `force=True` 只跳过「间隔 / 快照太新 / 退避」这三类软闸门，**不跳过时/日配额与安静时段**
    —— 配额才是真正的防风控底线。
    """
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    facts = dict(stats if stats is not None else _load_stats(store, now))
    if store is None and not stats:
        return Decision(allowed=False, code=CODE_NO_DB, reason=reason, min_interval_ms=0,
                        message="没有可用数据库：读不到采集历史，拒绝自动采集（避免失控频率）",
                        stats=facts)

    counts = facts.get("counts") or {}
    last_attempt = facts.get("last_attempt_ms")
    since_last = (now - int(last_attempt)) if last_attempt else None
    base = policy.interval_for(reason)
    interval = jittered_interval(base, policy.jitter_ratio,
                                 seed=int(counts.get("hour1", 0)) * 97 + len(reason))
    common = {"stats": facts, "reason": reason, "min_interval_ms": interval,
              "since_last_ms": since_last, "snapshot_age_ms": facts.get("snapshot_age_ms")}

    # 1) 硬配额：时 / 日（force 也不能越）
    if int(counts.get("day1", 0)) >= policy.max_per_day:
        return Decision(allowed=False, code=CODE_QUOTA_DAY,
                        message=f"24 小时内已取 {counts.get('day1')} 次，达到上限 "
                                f"{policy.max_per_day} 次（人工强制也不能越过）—— 明天再来",
                        **common)
    if int(counts.get("hour1", 0)) >= policy.max_per_hour:
        oldest = _oldest_in_window(store, now, 3600 * 1000)
        wait = max(0, (oldest + 3600 * 1000 - now)) if oldest else 60_000
        return Decision(allowed=False, code=CODE_QUOTA_HOUR, wait_ms=wait,
                        message=f"1 小时内已取 {counts.get('hour1')} 次，达到上限 "
                                f"{policy.max_per_hour} 次 —— 还要等 {wait // 1000} 秒才有额度"
                                "（人工强制也不能越过）",
                        **common)

    # 2) 安静时段（只约束自动路径）
    if reason in (REASON_AUTO, REASON_STARTUP, REASON_TIMER) and \
            in_quiet_hours(now, policy.quiet_hours) and not force:
        return Decision(allowed=False, code=CODE_QUIET, wait_ms=0,
                        message=f"现在落在安静时段 {policy.quiet_hours}：自动采集暂停"
                                "（手点按钮或 --force 可以立即取）",
                        **common)

    # 2.5) 额度预算：把本小时剩余次数摊到本小时剩余时间 —— 防「一小时前段打光、后面干等」
    #      只约束自动路径；用户手点 / 脚本刷新不受它限（配额仍受上面的硬闸门）。
    #      只在预算**明显宽于**基本间隔时才拦：60 次/小时的自然节奏就是 60 秒，
    #      若预算算出来 59 秒也拦，等于把「一分钟一次」硬生生压成「一分半一次」。
    if reason in (REASON_AUTO, REASON_TIMER) and not force:
        gap = budget_gap_ms(facts, now, policy)
        if gap > 0 and gap * 2 > interval * 3 and since_last is not None and since_last < gap:
            return Decision(allowed=False, code=CODE_QUOTA_BUDGET,
                            wait_ms=gap - since_last,
                            message=f"采集额度预算：本小时已取 {counts.get('hour1', 0)}/"
                                    f"{policy.max_per_hour} 次。为了把额度摊到这一小时"
                                    f"（不然前半段打光、后面干等），自动刷新至少隔 "
                                    f"{max(1, gap // 1000)} 秒 —— "
                                    f"还差 {max(1, (gap - since_last) // 1000)} 秒。"
                                    "手点「获取最新数据」不受这条限制",
                            **common)

    # 3) 失败退避
    streak = int(facts.get("fail_streak") or 0)
    wait_backoff = backoff_ms(streak, policy)
    if wait_backoff and since_last is not None and since_last < wait_backoff and not force:
        return Decision(allowed=False, code=CODE_BACKOFF, wait_ms=wait_backoff - since_last,
                        message=f"最近连续失败 {streak} 次，退避 {wait_backoff // 1000} 秒"
                                f"（还差 {(wait_backoff - since_last) // 1000} 秒）—— 多半是 "
                                "token 过期或服务端抖动，先去修因",
                        **common)

    # 4) 快照太新（连点合并）
    age = facts.get("snapshot_age_ms")
    if age is not None and age < policy.min_snapshot_age_ms and not force:
        return Decision(allowed=False, code=CODE_SNAPSHOT_FRESH,
                        wait_ms=policy.min_snapshot_age_ms - int(age),
                        message=f"当前快照只有 {int(age) // 1000} 秒新"
                                f"（阈值 {policy.min_snapshot_age_ms // 1000} 秒）—— "
                                "没有新信息可取，先别发",
                        **common)

    # 5) 最小间隔（含抖动）
    if since_last is not None and since_last < interval and not force:
        return Decision(allowed=False, code=CODE_TOO_SOON, wait_ms=interval - since_last,
                        message=f"距上一次采集只过了 {since_last // 1000} 秒"
                                f"（本次要求 ≥ {interval // 1000} 秒，含 ±"
                                f"{int(policy.jitter_ratio * 100)}% 抖动）—— "
                                f"还要等 {(interval - since_last) // 1000} 秒",
                        **common)

    spend = "（人工强制）" if force else ""
    since_text = f"{since_last // 1000} 秒" if since_last is not None else "还没取过"
    return Decision(allowed=True, code=CODE_OK, wait_ms=0,
                    message=(f"距上次 {since_text}、快照龄 "
                             f"{(age or 0) // 1000} 秒、本小时 {counts.get('hour1', 0)}/"
                             f"{policy.max_per_hour}、24 小时 {counts.get('day1', 0)}/"
                             f"{policy.max_per_day}{spend}"),
                    **common)


def _oldest_in_window(store, now_ms: int, window_ms: int) -> int | None:
    """窗口内最早一次采集的时刻（用于算「配额什么时候回来」）。"""
    if store is None:
        return None
    rows = store.fetch_log(limit=200, since_ms=now_ms - window_ms)
    stamps = [int(row["at_ms"]) for row in rows if row.get("at_ms") is not None]
    return min(stamps) if stamps else None


def next_allowed_ms(store, *, policy: Policy | None = None,
                    now_ms: int | None = None) -> int | None:
    """下一次最早可以采集的时刻（估）：把各闸门的等待取最大值。"""
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    waits: list[int] = []
    for reason in (REASON_AUTO, REASON_TIMER):
        decision = decide(store, reason=reason, now_ms=now, policy=policy)
        if decision.allowed:
            waits.append(0)
        else:
            waits.append(decision.wait_ms if decision.code != CODE_QUOTA_DAY else 24 * 3600 * 1000)
    return now + (max(waits) if waits else 0)


# ============================================================================
# 三、留痕
# ============================================================================

def record(store, *, reason: str = REASON_AUTO, ok: bool = True, http_status: str = "",
           result_code: int | None = None, snapshot_id: int | None = None,
           duration_ms: int | None = None, at_ms: int | None = None, note: str = "",
           error: str = "") -> int | None:
    """记一次**真发**（成功/失败都记）→ `fetch_log.id`。

    只记真发的尝试：本地被拒绝的那些**不写**，否则会把配额自己吃光、也会污染失败连击。
    `waited_ms` 由这里自己算（距上一次真发的间隔），审计时一眼能看出节奏。
    """
    if store is None:
        return None
    now = int(at_ms if at_ms is not None else time.time() * 1000)
    summary = store.fetch_summary(now_ms=now)
    last = summary.get("last_attempt_ms")
    waited = (now - int(last)) if last else None
    if snapshot_id is None:
        snapshot_id = (store.current_snapshot() or {}).get("id")
    return store.log_fetch(reason=reason, ok=ok, http_status=http_status,
                           result_code=result_code, snapshot_id=snapshot_id,
                           waited_ms=waited, duration_ms=duration_ms, at_ms=now,
                           note=note, error=error)


def status(store, *, policy: Policy | None = None, now_ms: int | None = None) -> dict:
    """给界面/CLI 用的一页：能不能取、还差多久、配额剩多少、最近节奏。"""
    policy = policy or DEFAULT_POLICY
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    decision = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy)
    manual = decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy)
    stats = decision.stats if decision.stats else _load_stats(store, now)
    counts = (stats.get("counts") or {}) if stats else {}
    return {
        "now_ms": now,
        "allowed": decision.allowed,
        "code": decision.code,
        "message": decision.message,
        "wait_ms": decision.wait_ms,
        "manual_allowed": manual.allowed,
        "manual_wait_ms": manual.wait_ms,
        "manual_message": manual.message,
        "interval_ms": decision.min_interval_ms,
        "since_last_ms": decision.since_last_ms,
        "snapshot_age_ms": decision.snapshot_age_ms,
        "hour_used": counts.get("hour1", 0),
        "hour_left": max(0, policy.max_per_hour - int(counts.get("hour1", 0))),
        "day_used": counts.get("day1", 0),
        "day_left": max(0, policy.max_per_day - int(counts.get("day1", 0))),
        "fail_streak": (stats or {}).get("fail_streak", 0),
        "next_allowed_ms": next_allowed_ms(store, policy=policy, now_ms=now),
        # 额度回血时刻：主闸门是「每小时 60 次」，所以回血时刻 = 本小时窗口里最早那次滑出
        # 1 小时窗口的时间（配额用尽时告诉用户「几点能再用」）；没有 1 小时内的记录再看 24h。
        "quota_reset_ms": (int(stats["oldest_hour_ms"]) + HOUR_WINDOW_MS
                           if stats and stats.get("oldest_hour_ms")
                           else (int(stats["oldest_day_ms"]) + DAY_WINDOW_MS
                                 if stats and stats.get("oldest_day_ms") else None)),
        "policy": asdict(policy),
    }


def describe_status(info: dict) -> str:
    """人话一行/两行（看板状态栏与 CLI 共用）。"""
    since = info.get("since_last_ms")
    age = info.get("snapshot_age_ms")
    bits = []
    if since is None:
        bits.append("今天还没取过")
    else:
        bits.append(f"距上次采集 {since // 1000}s")
    if age is not None:
        bits.append(f"快照龄 {age // 1000}s")
    bits.append(f"配额 本小时 {info['hour_used']}/{info['policy']['max_per_hour']}"
                f"、24h {info['day_used']}/{info['policy']['max_per_day']}")
    if info.get("fail_streak"):
        bits.append(f"连续失败 {info['fail_streak']} 次")
    if info.get("allowed"):
        head = "✓ 现在可以采集"
    elif info.get("code") in (CODE_QUOTA_DAY, CODE_QUOTA_HOUR):
        reset = info.get("quota_reset_ms")
        when = (f"，约 {time.strftime('%H:%M', time.localtime(reset / 1000))} 恢复"
                if reset else "")
        head = f"⛔ 采集配额用尽{when}"
    elif info.get("code") == CODE_QUOTA_BUDGET:
        head = f"⏳ 份额留给后面（还差 {max(1, info['wait_ms'] // 1000)} 秒）"
    else:
        head = f"⏳ 暂不采集（还差 {info['wait_ms'] // 1000}s）"
    return head + " ｜ " + " ｜ ".join(bits)


# ============================================================================
# 四、命令行
# ============================================================================

def open_store(db_path: Path, *, no_db: bool = False):
    if no_db:
        return None
    import lover_db

    return lover_db.Store(db_path)


def cmd_check(store, args) -> int:
    policy = _policy_from_args(args)
    decision = decide(store, reason=args.reason, policy=policy, force=bool(args.force))
    print(decision.describe())
    if decision.since_last_ms is not None:
        print(f"  距上次真发：{decision.since_last_ms} ms ｜ 本次要求间隔："
              f"{decision.min_interval_ms} ms（含抖动）")
    if decision.snapshot_age_ms is not None:
        print(f"  快照龄：{decision.snapshot_age_ms} ms ｜ 连续失败："
              f"{(decision.stats or {}).get('fail_streak', 0)} 次")
    counts = (decision.stats or {}).get("counts") or {}
    print(f"  已用配额：1 小时 {counts.get('hour1', 0)}/{policy.max_per_hour} ｜ "
          f"24 小时 {counts.get('day1', 0)}/{policy.max_per_day}")
    nxt = next_allowed_ms(store, policy=policy)
    if nxt:
        print(f"  下一次最早可采集：{time.strftime('%H:%M:%S', time.localtime(nxt / 1000))}"
              f"（还差 {(nxt - int(time.time() * 1000)) // 1000} 秒）")
    return 0 if decision.allowed else 2


def _policy_from_args(args) -> Policy:
    """CLI 参数覆盖策略（不给就用默认）。"""
    kwargs: dict = {}
    if getattr(args, "min_interval", None):
        kwargs["auto_min_interval_ms"] = int(args.min_interval * 1000)
        kwargs["timer_min_interval_ms"] = max(kwargs["auto_min_interval_ms"],
                                              DEFAULT_POLICY.timer_min_interval_ms)
    if getattr(args, "max_per_hour", None):
        kwargs["max_per_hour"] = int(args.max_per_hour)
    if getattr(args, "max_per_day", None):
        kwargs["max_per_day"] = int(args.max_per_day)
    if getattr(args, "jitter", None) is not None:
        kwargs["jitter_ratio"] = float(args.jitter)
    if getattr(args, "quiet", None):
        start, end = (int(x) for x in str(args.quiet).split("-"))
        kwargs["quiet_hours"] = (start, end)
    return Policy(**kwargs) if kwargs else DEFAULT_POLICY


def main() -> int:
    parser = argparse.ArgumentParser(
        description="采集节流器：决定现在能不能取最新数据（防触发风控），并留痕")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 文件路径")
    parser.add_argument("--no-db", action="store_true", help="不读库（只用于自检/调试）")
    parser.add_argument("--status", action="store_true", help="总览：能不能取 / 配额 / 节奏")
    parser.add_argument("--check", action="store_true", help="单问一次：允许 → 0，拒绝 → 2")
    parser.add_argument("--reason", default=REASON_AUTO,
                        help=f"采集原因：{' / '.join(REASONS)}")
    parser.add_argument("--force", action="store_true",
                        help="跳过间隔/快照太新/退避（**不跳**时·日配额与安静时段）")
    parser.add_argument("--min-interval", type=float, metavar="SECONDS",
                        help="覆盖自动刷新最小间隔（秒）")
    parser.add_argument("--max-per-hour", type=int, help="覆盖每小时上限")
    parser.add_argument("--max-per-day", type=int, help="覆盖 24 小时上限")
    parser.add_argument("--jitter", type=float, help="覆盖抖动比例（0~1）")
    parser.add_argument("--quiet", metavar="START-END", help="安静时段，例 2-6")
    parser.add_argument("--log", type=int, nargs="?", const=20, metavar="LIMIT",
                        help="列出最近几次采集尝试（等同 lover_db --fetch-log）")
    parser.add_argument("--selftest", action="store_true", help="离线自检（不发包）")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    store = open_store(Path(args.db), no_db=args.no_db)
    try:
        if args.log is not None:
            import lover_db

            return lover_db.cmd_fetch_log(store, args.log)
        if args.check:
            return cmd_check(store, args)
        info = status(store, policy=_policy_from_args(args))
        print(describe_status(info))
        print(f"  策略：自动 {info['policy']['auto_min_interval_ms'] // 1000}s / 启动 "
              f"{info['policy']['startup_min_interval_ms'] // 1000}s / 手动 "
              f"{info['policy']['manual_min_interval_ms'] // 1000}s（±"
              f"{int(info['policy']['jitter_ratio'] * 100)}% 抖动）｜ 上限 每小时 "
              f"{info['policy']['max_per_hour']} 次、24 小时 {info['policy']['max_per_day']} 次"
              + (f" ｜ 安静时段 {info['policy']['quiet_hours']}"
                 if info["policy"].get("quiet_hours") else ""))
        if info.get("manual_allowed"):
            print("  手动按钮：现在可以取")
        else:
            print(f"  手动按钮：还要等 {info['manual_wait_ms'] // 1000} 秒 —— "
                  f"{info['manual_message']}")
        return 0
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


# ============================================================================
# 五、离线自检
# ============================================================================

def selftest() -> int:
    """自检：抖动/退避/六类闸门/配额何时回补/留痕口径（不发包、不碰真库）。"""
    import tempfile

    import lover_db

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    now = 1792158465460
    policy = Policy()

    # --- 抖动与退避：确定性 ---
    a = jittered_interval(180_000, 0.2, seed=7)
    b = jittered_interval(180_000, 0.2, seed=7)
    check("抖动是确定性的（同 seed 同结果）", a == b, f"{a} vs {b}")
    check("抖动落在 ±20% 内", 180_000 * 0.79 <= a <= 180_000 * 1.21, str(a))
    samples = {jittered_interval(180_000, 0.2, seed=i) for i in range(50)}
    check("抖动确实在变（不是常数）", len(samples) > 5, str(len(samples)))
    check("ratio=0 时不抖", jittered_interval(1000, 0.0, seed=1) == 1000)
    check("退避：失败 1 次=120s、2 次=240s、3 次=480s",
          [backoff_ms(n, policy) for n in (1, 2, 3)] == [120_000, 240_000, 480_000],
          str([backoff_ms(n, policy) for n in (1, 2, 3)]))
    check("退避有上限 30 分钟", backoff_ms(20, policy) == 1_800_000, str(backoff_ms(20, policy)))
    check("没失败就没有退避", backoff_ms(0, policy) == 0)

    # --- 安静时段（含跨零点）---
    def hour_ms(hour: int) -> int:
        stamp = time.mktime((2026, 10, 16, hour, 30, 0, 0, 0, -1))
        return int(stamp * 1000)

    check("安静时段 2-6：03:30 命中、09:30 不命中",
          in_quiet_hours(hour_ms(3), (2, 6)) and not in_quiet_hours(hour_ms(9), (2, 6)))
    check("跨零点安静时段 22-6：23:30 与 03:30 都命中、12:30 不命中",
          in_quiet_hours(hour_ms(23), (22, 6)) and in_quiet_hours(hour_ms(3), (22, 6))
          and not in_quiet_hours(hour_ms(12), (22, 6)))
    check("不配安静时段 = 从不命中", not in_quiet_hours(hour_ms(3), None))

    tmp = Path(tempfile.mkdtemp(prefix="lover_pace_selftest_"))
    try:
        store = lover_db.Store(tmp / "pace.sqlite3")

        # --- 冷启动：没有任何采集历史 → 允许 ---
        decision = decide(store, reason=REASON_STARTUP, now_ms=now, policy=policy)
        check("没有任何历史时允许采集（冷启动不卡）",
              decision.allowed and decision.code == CODE_OK, decision.describe())

        # --- 刚取过（快照很新）→ 拒绝，且原因说得清 ---
        doc = {"result": 1, "messages": [
            {"op_time": now - 1000, "msg_type": 2, "yards": [], "fields": []}]}
        store.save_snapshot(doc, {"note": "selftest"}, source="selftest", kind="selftest")
        with store._lock, store._conn:                        # noqa: SLF001 —— 自检固定基准
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (now - 20_000,))  # noqa: SLF001
        store.log_fetch(reason=REASON_MANUAL, ok=True, at_ms=now - 20_000, waited_ms=None,
                        snapshot_id=1, http_status="200", result_code=1)
        decision = decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy)
        check("20 秒前刚取过 → 拒绝（快照太新）",
              not decision.allowed and decision.code == CODE_SNAPSHOT_FRESH, decision.describe())
        check("拒绝时给出「还差多久」", decision.wait_ms == 25_000, str(decision.wait_ms))
        check("--force 可以越过「快照太新」",
              decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy,
                     force=True).allowed)

        # --- 最小间隔（快照已旧，但距上次采集不够）---
        with store._lock, store._conn:                        # noqa: SLF001
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (now - 600_000,))  # noqa: SLF001
        # 关掉「额度预算」这一维，才测得到纯粹的间隔闸门（预算另有专门用例）
        no_budget = dict(_load_stats(store, now))
        no_budget["oldest_hour_ms"] = None
        no_budget["oldest_day_ms"] = None
        auto = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy, stats=no_budget)
        manual = decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy, stats=no_budget)
        check("快照 10 分钟旧、但 20 秒前才取过 → 自动路径拒绝（间隔不足）",
              not auto.allowed and auto.code == CODE_TOO_SOON, auto.describe())
        check("间隔闸门用的是抖动后的值（60s ±20% 内）",
              48_000 <= auto.min_interval_ms <= 72_000, str(auto.min_interval_ms))
        check("自动比手动严：同一次手动只差十几秒、自动还要等 20 秒以上",
              manual.wait_ms < 20_000 and auto.wait_ms > 20_000,
              f"manual={manual.wait_ms} / auto={auto.wait_ms}")

        # --- 额度预算（2026-10-19：配额由「24h 60 次」改为「每小时 60 次」，预算窗口同步收窄）---
        gap = budget_gap_ms(_load_stats(store, now), now, policy)
        check("额度预算：本小时剩 59 次 / 窗口还剩 ~1 小时 → 约 60 秒一次",
              55_000 <= gap <= 70_000, f"{gap} ms")
        relaxed = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy)
        check("预算与 1 分钟节奏重叠时不额外拦（拒绝原因是间隔，不是预算）",
              relaxed.code == CODE_TOO_SOON, relaxed.describe())
        burst = dict(_load_stats(store, now))
        burst["counts"] = dict(burst.get("counts") or {}, hour1=55)
        burst["oldest_hour_ms"] = now - 600_000            # 本小时只剩 5 次、还剩 50 分钟
        burst_gap = budget_gap_ms(burst, now, policy)
        check("本小时前 10 分钟就打掉 55 次 → 预算拉长到 10 分钟一次（护住后 50 分钟）",
              9 * 60_000 <= burst_gap <= 11 * 60_000, f"{burst_gap // 60_000} 分钟")
        bursted = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy, stats=burst)
        check("额度烧得比节奏快 → 自动路径被预算拦下",
              not bursted.allowed and bursted.code == CODE_QUOTA_BUDGET, bursted.describe())
        manual_dec = decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy)
        check("预算只拦自动路径：手点不会被预算拦（最多被 30 秒间隔拦）",
              manual_dec.code != CODE_QUOTA_BUDGET, manual_dec.describe())
        tight = dict(_load_stats(store, now))
        tight["counts"] = dict(tight.get("counts") or {}, hour1=59)   # 只剩 1 次
        tight["oldest_hour_ms"] = now - 60_000
        tight_gap = budget_gap_ms(tight, now, policy)
        check("只剩 1 次额度 → 预算拉长到 ~59 分钟（本小时别再抢）",
              tight_gap > 30 * 60_000, f"{tight_gap / 60_000:.0f} 分钟")

        # --- 失败退避（失败必须是**最近**的几次）---
        store.log_fetch(reason=REASON_AUTO, ok=False, at_ms=now - 10_000,
                        http_status="401", error="token 过期")
        store.log_fetch(reason=REASON_AUTO, ok=False, at_ms=now - 5_000,
                        http_status="401", error="token 过期")
        decision = decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy, force=False)
        check("连续失败 2 次 → 退避 240 秒（即使手动也拦）",
              not decision.allowed and decision.code == CODE_BACKOFF, decision.describe())
        check("退避时长按失败次数算（2 次 → 240s，还差 240s−5s）",
              decision.stats["fail_streak"] == 2
              and 235_000 <= decision.wait_ms <= 240_000,
              f"streak={decision.stats['fail_streak']} wait={decision.wait_ms}")
        check("--force 可以越过退避（会标记为人工强制）",
              decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy,
                     force=True).allowed)

        # --- 配额：1 小时 60 次 ---
        with store._lock, store._conn:                        # noqa: SLF001
            store._conn.execute("DELETE FROM fetch_log")      # noqa: SLF001
        for index in range(policy.max_per_hour + 1):           # 61 条，都在最近 40 分钟里
            store.log_fetch(reason=REASON_AUTO, ok=True, at_ms=now - 2_400_000 + index * 1000,
                            http_status="200")
        counts = store.fetch_summary(now_ms=now)["counts"]
        check(f"窗口计数正确（刚写 {policy.max_per_hour + 1} 条，1 小时内都是这么多）",
              counts["hour1"] == policy.max_per_hour + 1, str(counts))
        decision = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy)
        check("1 小时超过 60 次 → 拒绝（配额）",
              not decision.allowed and decision.code == CODE_QUOTA_HOUR, decision.describe())
        check("配额闸门**连 force 都过不去**（真风控底线）",
              not decide(store, reason=REASON_MANUAL, now_ms=now, policy=policy,
                         force=True).allowed)
        check("配额拒绝时给出「还要等多久」（等最早那次滑出窗口）",
              0 < decision.wait_ms <= 3600_000, str(decision.wait_ms))

        # 配额回补：把窗口内的记录整体往前推 2 小时 → 重新放行
        with store._lock, store._conn:                        # noqa: SLF001
            store._conn.execute("UPDATE fetch_log SET at_ms = at_ms - ?", (7_200_000,))  # noqa: SLF001
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (now - 900_000,))  # noqa: SLF001
        check("窗口滑过之后重新放行（配额会自己回补）",
              decide(store, reason=REASON_AUTO, now_ms=now, policy=policy).allowed)

        # --- 日配额（1440 次数学兜底；用缩小版策略验闸门本身）---
        small = Policy(max_per_hour=1_000, max_per_day=5)
        decision = decide(store, reason=REASON_AUTO, now_ms=now, policy=small, force=True)
        check("24 小时超上限 → 拒绝（force 也不行）",
              not decision.allowed and decision.code == CODE_QUOTA_DAY, decision.describe())
        check("日配额拒绝会说明「明天再来」",
              "24 小时" in decision.message, decision.message)

        # --- 安静时段：只拦自动 ---
        quiet = Policy(quiet_hours=(2, 6))
        night = hour_ms(3)
        with store._lock, store._conn:                        # noqa: SLF001
            store._conn.execute("DELETE FROM fetch_log")      # noqa: SLF001
            # 注意：基准要跟着 night 走 —— 否则「凌晨 3 点」看 22 点的快照会被判成未来/太新
            store._conn.execute("UPDATE snapshot SET taken_ms = ?", (night - 900_000,))  # noqa: SLF001
        decision = decide(store, reason=REASON_AUTO, now_ms=night, policy=quiet)
        check("安静时段拦自动采集", not decision.allowed and decision.code == CODE_QUIET,
              decision.describe())
        check("安静时段不拦手动", decide(store, reason=REASON_MANUAL, now_ms=night,
                                        policy=quiet).allowed)
        check("安静时段 --force 可越过",
              decide(store, reason=REASON_AUTO, now_ms=night, policy=quiet, force=True).allowed)

        # --- 留痕：record 自己算 waited_ms，且被拒绝的不写库 ---
        with store._lock, store._conn:                        # noqa: SLF001
            store._conn.execute("DELETE FROM fetch_log")      # noqa: SLF001
        first = record(store, reason=REASON_STARTUP, ok=True, at_ms=now - 600_000,
                       http_status="200", result_code=1)
        second = record(store, reason=REASON_AUTO, ok=False, at_ms=now - 10_000,
                        http_status="500", error="服务端 500")
        rows = store.fetch_log(limit=5)
        check("record 写库并返回 id", bool(first) and bool(second), f"{first}/{second}")
        check("第一条没有 waited（是首次采集）", rows[-1]["waited_ms"] is None, str(rows[-1]))
        check("第二条 waited = 距上一次真发的间隔",
              int(rows[0]["waited_ms"]) == 590_000, str(rows[0]["waited_ms"]))
        check("失败也留痕（含错误原因）",
              int(rows[0]["ok"]) == 0 and "500" in str(rows[0]["error"]), str(rows[0]))
        # 重新取一次事实（上面刚写了两条记录）；关掉预算维度，测纯粹的退避闸门
        backoff_stats = dict(_load_stats(store, now))
        backoff_stats["oldest_day_ms"] = None
        refused = decide(store, reason=REASON_AUTO, now_ms=now, policy=policy,
                         stats=backoff_stats)
        check("失败 → 自动路径被退避拦下", not refused.allowed
              and refused.code == CODE_BACKOFF, refused.describe())
        check("本地拒绝**不写库**（配额不会被自己吃光）",
              len(store.fetch_log(limit=10)) == 2, str(len(store.fetch_log(limit=10))))

        info = status(store, policy=policy, now_ms=now)
        check("status 汇总含：配额余量 / 失败连击 / 下次可采时刻",
              info["hour_left"] == policy.max_per_hour - 2 and info["fail_streak"] == 1
              and info["next_allowed_ms"] > now, str(info)[:200])
        check("describe_status 是给人看的一行（不吐裸 code）",
              "配额" in describe_status(info)
              and any(k in describe_status(info) for k in
                      ("可以采集", "暂不采集", "份额留给后面", "配额用尽"))
              and "quota_" not in describe_status(info),
              describe_status(info))

        # --- 没有数据库时拒绝自动采集（宁可不动，也别乱发）---
        check("没有库时拒绝自动采集（读不到历史就不发）",
              not decide(None, reason=REASON_AUTO, now_ms=now).allowed
              and decide(None, reason=REASON_AUTO, now_ms=now).code == CODE_NO_DB)
        check("没有库时 record 不炸（返回 None）",
              record(None, reason=REASON_AUTO, ok=True) is None)
    finally:
        for item in sorted(tmp.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            tmp.rmdir()
        except OSError:
            pass

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 策略默认：自动 "
          f"{DEFAULT_POLICY.auto_min_interval_ms // 1000}s ｜ 上限 "
          f"{DEFAULT_POLICY.max_per_hour}/h、{DEFAULT_POLICY.max_per_day}/24h")
    for failure in failures:
        print(f"  ✗ {failure}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
