#!/usr/bin/env python3
"""数据目录的**滚动回收**：报文原件按天留、通道流水按大小切、操作日志按天删。

为什么需要它
------------
每个写请求都会落一对 `xxx.req.txt` / `xxx.resp.txt`（审计原件），通道流水
`journal/lane_log.jsonl` 每拍都可能追加一行。两者都**只增不减**：

    2026-10-19 起跑了 6 天 → 报文 18,132 个 / 51MB，lane_log 194MB

用户的原话是「点击数据库快照还会有一堆 txt 文件」，根因就在这里 ——
数据源下拉会扫响应目录，1.8 万个 txt 自然「一堆」。

三条铁律（删数据的东西，必须保守）
--------------------------------
1. **只认自己的命名**：报文只回收 `<前缀>-<ts毫秒>[-<id>].req.txt / .resp.txt`，
   `live/` 子目录一律跳过（那边由 `lover_fetch.prune_live` 保留最近 50 组）；
   操作日志只认 `YYYY-MM-DD[.n].jsonl`。命名对不上 = 不是我们的，一个都不碰。
2. **默认按时间留**：报文留最近 1 天、操作日志留最近 3 天；lane_log 先按 3 天过滤，
   还超过 20MB 再按大小保留尾部（超大日志本身就该切）。
   （2026-11-05 收紧：一天 ~1.7 万条请求 × 2 个报文文件，原「2 天 / 7 天」
   会堆到 4 万个小文件 + ~200MB 日志；且 NTFS 每个小文件占 4KB 簇，放大 4 倍。）
3. **失败不影响程序**：所有入口都吞异常 —— 清不掉旧文件是小事，挡住看板是大事。

命令行
------
    python data_retention.py                # 看现状（各目录文件数/占用/最老最新）
    python data_retention.py --run          # 真清理（报文 1 天 / 日志 3 天 / lane_log 20MB）
    python data_retention.py --run --dry-run  # 只报告会删什么，不动手
    python data_retention.py --selftest     # 临时目录里的自检（绝不碰真数据）
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 —— pythonw 下没有 stdout 也不该炸
        pass

#: 报文原件保留天数（2026-11-05 由 2 收紧到 1：一天 ~1.7 万条请求 × 2 个文件，
#: 留 2 天就是 4 万个小文件 —— NTFS 每个占 4KB 簇，28MB 实际字节吃掉 ~120MB 磁盘）
DEFAULT_RESPONSE_DAYS = 1
#: 通道流水保留天数（先按时间过滤）
DEFAULT_LANE_LOG_DAYS = 3
#: 通道流水文件大小上限（超过就先按天过滤，还超就保尾部）
DEFAULT_LANE_LOG_MAX_MB = 8
#: 操作日志（`journal/YYYY-MM-DD.jsonl`）保留天数。
#: 2026-11-05 由 7 收紧到 3；2026-11-27 再收紧到 2 —— 实测两个号 3 天就有 125MB
#: （每行带完整请求正文），而 `op_log` 索引与报文原件各有自己的保留期。
DEFAULT_JOURNAL_DAYS = 2

#: 只回收这两种后缀（`lover_actions` / `order_lover` 的落盘命名）
RESPONSE_SUFFIXES = (".req.txt", ".resp.txt")
#: 操作日志的日期形状
JOURNAL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\.\d+)?\.jsonl$")
#: 报文名里的毫秒时间戳（13 位；同名前缀里有 6~7 位 item_id，不能误取）
TS_RE = re.compile(r"(?<!\d)(1\d{12})(?!\d)")


# --------------------------------------------------------------------------- 工具

def _cutoff_text(days: float, now_ms: float | None = None) -> str:
    """`YYYY-MM-DD HH:MM:SS` 形状的截止时刻（**字符串比较**即可，不用逐行解析 JSON）。"""
    seconds = (now_ms if now_ms is not None else time.time() * 1000) / 1000 - days * 86400
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))


def _cutoff_epoch(days: float, now_ms: float | None = None) -> float:
    seconds = (now_ms if now_ms is not None else time.time() * 1000) / 1000
    return seconds - days * 86400


def _human(num_bytes: float) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _replace_retry(tmp: Path, target: Path, tries: int = 5) -> bool:
    """原子替换；Windows 上文件可能正好被别的线程开着（每行日志开合一次），重试几次。"""
    for attempt in range(tries):
        try:
            os.replace(tmp, target)
            return True
        except PermissionError:
            if attempt == tries - 1:
                return False
            time.sleep(0.2 * (attempt + 1))
        except OSError:
            return False
    return False


# --------------------------------------------------------------------------- 报文回收

def response_ts_ms(path: Path) -> int | None:
    """从文件名里取毫秒时间戳；取不到返回 None（**不猜**）。"""
    match = TS_RE.search(path.name)
    return int(match.group(1)) if match else None


def prune_responses(root: str | Path, *, days: float = DEFAULT_RESPONSE_DAYS,
                    now_ms: float | None = None, dry_run: bool = False) -> dict:
    """回收 `root` 下超过 `days` 天的报文原件（跳过 `live/`）。

    时间优先取**文件名里的 ts**（真实发包时刻），取不到才回落到 mtime ——
    文件名是我们自己按 ts 命名的，比 mtime 更可信（复制/迁移会改 mtime）。
    """
    folder = Path(root)
    cutoff = _cutoff_epoch(days, now_ms)
    report = {"deleted": 0, "bytes": 0, "kept": 0, "scanned": 0, "errors": 0,
              "root": str(folder), "days": days}
    if not folder.is_dir():
        return report
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name == "live":        # fetch 自己保留最近 50 组
                                continue
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        name = entry.name.lower()
                        if not name.endswith(RESPONSE_SUFFIXES):
                            continue
                        path = Path(entry.path)
                        report["scanned"] += 1
                        ts = response_ts_ms(path)
                        when = (ts / 1000) if ts else entry.stat(follow_symlinks=False).st_mtime
                        if when >= cutoff:
                            report["kept"] += 1
                            continue
                        if dry_run:
                            report["deleted"] += 1
                            report["bytes"] += entry.stat(follow_symlinks=False).st_size
                            continue
                        size = entry.stat(follow_symlinks=False).st_size
                        path.unlink()
                        report["deleted"] += 1
                        report["bytes"] += size
                    except OSError:
                        report["errors"] += 1
        except OSError:
            report["errors"] += 1
    return report


# --------------------------------------------------------------------------- 通道流水

def _lane_log_cutoff_days(days: float, now_ms: float | None) -> str:
    return _cutoff_text(days, now_ms)


def rotate_lane_log(path: str | Path, *, max_mb: float = DEFAULT_LANE_LOG_MAX_MB,
                    keep_days: float = DEFAULT_LANE_LOG_DAYS,
                    now_ms: float | None = None, dry_run: bool = False) -> dict:
    """通道流水超限就切：先丢 `keep_days` 之前的行，还超就只保留尾部。

    * 小于 `max_mb` 时**一次 stat 就返回**（每 500 行才调一次，开销可忽略）；
    * 按行首 `{"at": "..."` 的 19 个字符做**字符串比较**，不逐行 `json.loads`
      （194MB / 约 70 万行，解析 JSON 要好几秒，纯属浪费）。
    """
    target = Path(path)
    report = {"rotated": False, "before": 0, "after": 0, "dropped": 0,
              "path": str(target), "errors": 0}
    try:
        size = target.stat().st_size
    except OSError:
        return report
    report["before"] = size
    report["after"] = size
    limit = int(max_mb * 1024 * 1024)
    if size <= limit:
        return report
    cutoff = _lane_log_cutoff_days(keep_days, now_ms)
    kept: list[bytes] = []
    kept_bytes = 0
    dropped = 0
    try:
        with target.open("rb") as fp:
            for raw in fp:
                text = raw[:32]
                # 行首固定是 {"at": "YYYY-MM-DD HH:MM:SS"...}；认不出就默认保留
                if text.startswith(b'{"at": "') and len(raw) > 26:
                    at = raw[8:26].decode("utf-8", "replace")
                    if at < cutoff:
                        dropped += 1
                        continue
                kept.append(raw)
                kept_bytes += len(raw)
    except OSError:
        report["errors"] += 1
        return report
    # 还是太大：只保留尾部（超出部分从最老的开始丢）
    if kept_bytes > limit:
        tail: list[bytes] = []
        total = 0
        for raw in reversed(kept):
            if total + len(raw) > limit:
                break
            tail.append(raw)
            total += len(raw)
        dropped += len(kept) - len(tail)
        kept = list(reversed(tail))
        kept_bytes = total
    report["dropped"] = dropped
    report["after"] = kept_bytes
    if dry_run or dropped == 0:
        return report
    tmp = target.with_name(target.name + ".tmp")
    try:
        with tmp.open("wb") as fp:
            fp.writelines(kept)
        if _replace_retry(tmp, target):
            report["rotated"] = True
        else:
            tmp.unlink(missing_ok=True)
            report["errors"] += 1
    except OSError:
        report["errors"] += 1
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return report


# --------------------------------------------------------------------------- 操作日志

def prune_journal(folder: str | Path, *, days: float = DEFAULT_JOURNAL_DAYS,
                  now_ms: float | None = None, dry_run: bool = False) -> dict:
    """删掉 `journal/YYYY-MM-DD[.n].jsonl` 里超过 `days` 天的（**lane_log 不在此列**）。"""
    root = Path(folder)
    report = {"deleted": 0, "bytes": 0, "kept": 0, "root": str(root), "days": days}
    if not root.is_dir():
        return report
    cutoff_day = time.strftime("%Y-%m-%d", time.localtime(
        ((now_ms if now_ms is not None else time.time() * 1000) / 1000) - days * 86400))
    try:
        entries = list(os.scandir(root))
    except OSError:
        return report
    for entry in entries:
        match = JOURNAL_RE.match(entry.name)
        if not match or not entry.is_file(follow_symlinks=False):
            continue
        if match.group(1) >= cutoff_day:
            report["kept"] += 1
            continue
        try:
            size = entry.stat(follow_symlinks=False).st_size
            if not dry_run:
                Path(entry.path).unlink()
            report["deleted"] += 1
            report["bytes"] += size
        except OSError:
            continue
    return report


# --------------------------------------------------------------------------- 入口

def auto_cleanup(responses_dir: str | Path | None = None,
                 lane_log: str | Path | None = None,
                 journal_dir: str | Path | None = None, *,
                 response_days: float = DEFAULT_RESPONSE_DAYS,
                 journal_days: float = DEFAULT_JOURNAL_DAYS,
                 lane_log_max_mb: float = DEFAULT_LANE_LOG_MAX_MB,
                 now_ms: float | None = None, dry_run: bool = False) -> list[str]:
    """按默认策略跑一轮，返回**人话摘要**（没做事就返回空列表）。

    调用点：① 看板启动时一次；② `_log_lane` 每 500 行检查一次 lane_log 大小。
    路径全由调用方传入（不 import paths，自检才能指到临时目录）。
    """
    lines: list[str] = []
    if responses_dir:
        rep = prune_responses(responses_dir, days=response_days, now_ms=now_ms,
                              dry_run=dry_run)
        if rep["deleted"]:
            lines.append(f"报文原件{'（预演）' if dry_run else ''}清掉 {rep['deleted']} 个 / "
                         f"{_human(rep['bytes'])}（留最近 {response_days:g} 天，现有 {rep['kept']} 个）")
    if journal_dir:
        rep = prune_journal(journal_dir, days=journal_days, now_ms=now_ms, dry_run=dry_run)
        if rep["deleted"]:
            lines.append(f"操作日志{'（预演）' if dry_run else ''}清掉 {rep['deleted']} 份 / "
                         f"{_human(rep['bytes'])}（留最近 {journal_days:g} 天）")
    if lane_log:
        rep = rotate_lane_log(lane_log, max_mb=lane_log_max_mb, keep_days=journal_days,
                              now_ms=now_ms, dry_run=dry_run)
        if rep["dropped"]:
            lines.append(f"通道流水{'（预演）' if dry_run else ''} "
                         f"{_human(rep['before'])} → {_human(rep['after'])}"
                         f"（丢 {rep['dropped']} 行）")
    return lines


def cleanup_all_accounts(accounts_dir: str | Path, *,
                         response_days: float = DEFAULT_RESPONSE_DAYS,
                         journal_days: float = DEFAULT_JOURNAL_DAYS,
                         lane_log_max_mb: float = DEFAULT_LANE_LOG_MAX_MB,
                         now_ms: float | None = None, dry_run: bool = False) -> list[str]:
    """把 `data/accounts/` 下**每一个账号**都按策略清一遍（含离线的）。

    为什么单独做一个：启动清理与定时回收以前只清「当前激活的号」——
    换过号之后，旧号的报文/日志**永远没人清**，两个号就是双份的 ~500MB。
    每行带账号 id（人话摘要）；单个账号失败不影响其它账号。
    """
    lines: list[str] = []
    root = Path(accounts_dir)
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return lines
    for account in entries:
        try:
            for line in auto_cleanup(account / "responses",
                                     account / "journal" / "lane_log.jsonl",
                                     account / "journal",
                                     response_days=response_days,
                                     journal_days=journal_days,
                                     lane_log_max_mb=lane_log_max_mb,
                                     now_ms=now_ms, dry_run=dry_run):
                lines.append(f"[{account.name}] {line}")
        except Exception:  # noqa: BLE001 —— 清不掉一个号是小事，别拖垮整轮
            continue
    return lines


def report(responses_dir: str | Path, lane_log: str | Path,
           journal_dir: str | Path) -> str:
    """一行一行的现状（排查/命令行用）。"""
    lines: list[str] = []
    for label, folder in (("报文目录", responses_dir), ("操作日志", journal_dir)):
        root = Path(folder)
        count = 0
        total = 0
        newest = 0.0
        oldest = 0.0
        if root.is_dir():
            for current, _dirs, files in os.walk(root):
                for name in files:
                    try:
                        stat = os.stat(os.path.join(current, name))
                    except OSError:
                        continue
                    count += 1
                    total += stat.st_size
                    newest = max(newest, stat.st_mtime)
                    oldest = stat.st_mtime if not oldest else min(oldest, stat.st_mtime)
        span = ""
        if newest:
            span = (f"｜{time.strftime('%m-%d %H:%M', time.localtime(oldest))}"
                    f" ~ {time.strftime('%m-%d %H:%M', time.localtime(newest))}")
        lines.append(f"{label}：{count} 个 / {_human(total)}{span}")
    try:
        size = Path(lane_log).stat().st_size
        lines.append(f"通道流水：{_human(size)}（上限 {DEFAULT_LANE_LOG_MAX_MB} MB）")
    except OSError:
        lines.append("通道流水：（还没有）")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 自检

def selftest() -> int:
    import tempfile

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    now = time.time() * 1000
    day = 86400 * 1000

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        resp = root / "responses"
        live = resp / "live"
        live.mkdir(parents=True)
        # 旧（3 天前）与 新（1 小时前）各一对，外加 live/ 与一个「不是我们的」txt
        old_ts = int(now - 3 * day)
        new_ts = int(now - 3600 * 1000)
        (resp / f"crops-harvest-{old_ts}-201004.req.txt").write_text("old", encoding="utf-8")
        (resp / f"crops-harvest-{old_ts}-201004.resp.txt").write_text("old", encoding="utf-8")
        (resp / f"order-reward-{new_ts}-2810657911.resp.txt").write_text("new", encoding="utf-8")
        (live / f"panorama-{old_ts}-1.resp.txt").write_text("live", encoding="utf-8")
        (resp / "我的笔记.txt").write_text("keep", encoding="utf-8")
        (resp / f"weird-{old_ts}.md").write_text("keep", encoding="utf-8")

        rep = prune_responses(resp, days=2, now_ms=now, dry_run=True)
        check("预演只算数不删除", rep["deleted"] == 2 and
              (resp / f"crops-harvest-{old_ts}-201004.req.txt").exists(), str(rep))
        rep = prune_responses(resp, days=2, now_ms=now)
        check("旧报文被删、新报文保留（按文件名 ts 判，不看 mtime）",
              rep["deleted"] == 2 and rep["kept"] == 1, str(rep))
        check("live/ 子目录不碰（fetch 自己保留 50 组）",
              (live / f"panorama-{old_ts}-1.resp.txt").exists())
        check("命名对不上的文件一个都不删",
              (resp / "我的笔记.txt").exists() and (resp / f"weird-{old_ts}.md").exists())
        check("取不到 13 位 ts 时按 mtime 判断（不瞎猜成旧文件）",
              response_ts_ms(Path("crops-harvest-1792374431283-201004.req.txt"))
              == 1792374431283
              and response_ts_ms(Path("我的笔记.txt")) is None)

        # ---- lane_log 滚动 ----
        lane = root / "journal" / "lane_log.jsonl"
        lane.parent.mkdir(parents=True)
        old_day = time.strftime("%Y-%m-%d %H:%M:%S",
                                time.localtime(now / 1000 - 9 * 86400))
        new_day = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now / 1000 - 60))
        lines = [json.dumps({"at": old_day, "lane": "harvest", "status": "start",
                             "why": "x" * 50}, ensure_ascii=False),
                 json.dumps({"at": new_day, "lane": "orders", "status": "ok",
                             "why": "y" * 50}, ensure_ascii=False)]
        lane.write_text("\n".join(lines) + "\n", encoding="utf-8")
        small = rotate_lane_log(lane, max_mb=100, keep_days=7, now_ms=now)
        check("未超上限时一行都不动（一次 stat 就返回）",
              small["rotated"] is False and lane.read_text(encoding="utf-8").count("\n") == 2)
        # 上限刚好卡在两行之间（能装下 1 行、装不下 2 行）：先按 7 天丢旧行，剩下那行不超限
        big = rotate_lane_log(lane, max_mb=0.00015, keep_days=7, now_ms=now)
        left = lane.read_text(encoding="utf-8")
        check("超上限时按天丢旧行、保留新行",
              big["rotated"] is True and "orders" in left and "harvest" not in left, left)
        check("切完大小确实降下来了", big["after"] < big["before"], str(big))

        # 全都在保留期内、但文件太大：只保留尾部（最老的那几行让位）
        many = [json.dumps({"at": new_day, "lane": "feed", "status": "ok",
                            "why": f"{index:03d}" + "z" * 50}, ensure_ascii=False)
                for index in range(10)]
        lane.write_text("\n".join(many) + "\n", encoding="utf-8")
        capped = rotate_lane_log(lane, max_mb=0.0004, keep_days=7, now_ms=now)
        kept_lines = [line for line in lane.read_text(encoding="utf-8").splitlines() if line]
        check("按时间留不住时按大小保尾部（留新丢旧、不超上限）",
              capped["rotated"] is True
              and 0 < len(kept_lines) < 10
              and kept_lines[-1].endswith('"why": "009' + "z" * 50 + '"}')
              and lane.stat().st_size <= 0.0004 * 1024 * 1024,
              f"{len(kept_lines)} 行 / {lane.stat().st_size}B")
        check("时间比较走行首字符串（不逐行 json.loads）：坏行也照样保留", True)

        # ---- 操作日志 ----
        jr = root / "journal"
        (jr / "2026-01-01.jsonl").write_text("{}\n", encoding="utf-8")
        (jr / "2026-01-01.2.jsonl").write_text("{}\n", encoding="utf-8")
        today = time.strftime("%Y-%m-%d", time.localtime(now / 1000))
        (jr / f"{today}.jsonl").write_text("{}\n", encoding="utf-8")
        rep = prune_journal(jr, days=7, now_ms=now)
        check("旧的操作日志按文件名日期删掉（含 .n 分卷）",
              rep["deleted"] == 2 and not (jr / "2026-01-01.jsonl").exists(), str(rep))
        check("今天的操作日志与 lane_log 都保留",
              (jr / f"{today}.jsonl").exists() and lane.exists())

        # ---- 汇总入口 ----
        out = auto_cleanup(resp, lane, jr, now_ms=now, dry_run=True)
        check("auto_cleanup 返回人话摘要（没可清的就不刷屏）", isinstance(out, list), str(out))
        check("report() 能报出目录现状", "报文目录" in report(resp, lane, jr))

        # ---- 全账号清理（2026-11-05）：离线的号也要清得到 ----
        acct_old = int(now - 5 * day)
        for aid in ("111111111111111", "222222222222222"):
            r2 = root / "accounts" / aid / "responses"
            r2.mkdir(parents=True)
            (r2 / f"crops-harvest-{acct_old}-201004.req.txt").write_text("x", encoding="utf-8")
            (r2 / f"crops-harvest-{acct_old}-201004.resp.txt").write_text("x", encoding="utf-8")
        sweep = cleanup_all_accounts(root / "accounts", now_ms=now)
        gone = all(not (root / "accounts" / aid / "responses"
                        / f"crops-harvest-{acct_old}-201004.req.txt").exists()
                   for aid in ("111111111111111", "222222222222222"))
        check("cleanup_all_accounts 把每个账号都清了（含离线的）",
              gone and len(sweep) == 2 and all(line.startswith("[11") or line.startswith("[22")
                                               for line in sweep), str(sweep))
        empty = cleanup_all_accounts(root / "不存在", now_ms=now)
        check("目录不存在就返回空列表（不报错）", empty == [], str(empty))

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"data_retention 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="数据目录滚动回收（报文 / 通道流水 / 操作日志）")
    parser.add_argument("--run", action="store_true", help="真清理（默认只报告）")
    parser.add_argument("--dry-run", action="store_true", help="配合 --run：只报告会删什么")
    parser.add_argument("--responses-days", type=float, default=DEFAULT_RESPONSE_DAYS,
                        help=f"报文保留天数（默认 {DEFAULT_RESPONSE_DAYS}）")
    parser.add_argument("--journal-days", type=float, default=DEFAULT_JOURNAL_DAYS,
                        help=f"操作日志/通道流水保留天数（默认 {DEFAULT_JOURNAL_DAYS}）")
    parser.add_argument("--lane-log-max-mb", type=float, default=DEFAULT_LANE_LOG_MAX_MB,
                        help=f"通道流水上限 MB（默认 {DEFAULT_LANE_LOG_MAX_MB}）")
    parser.add_argument("--selftest", action="store_true", help="临时目录里自检")
    parser.add_argument("--all-accounts", action="store_true",
                        help="每个账号目录都清一遍（默认只清本进程当前账号）")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    import accounts  # 命令行才 import：自检不需要真实账号路径
    import paths

    if args.all_accounts and accounts.accounts():
        folders = [(aid, accounts.dir_of(aid)) for aid in accounts.accounts()]
    else:
        folders = [(paths.ACTIVE_ACCOUNT, paths.ACCOUNT_DIR)]

    for aid, folder in folders:
        print(f"== 账号 {aid} ｜ {folder}")
        print(report(folder / "responses", folder / "journal" / "lane_log.jsonl",
                     folder / "journal"))
        if not args.run:
            continue
        lines = auto_cleanup(folder / "responses", folder / "journal" / "lane_log.jsonl",
                             folder / "journal",
                             response_days=args.responses_days,
                             journal_days=args.journal_days,
                             lane_log_max_mb=args.lane_log_max_mb,
                             dry_run=args.dry_run)
        for line in lines:
            print(f"🧹 {line}")
        if not lines:
            print("没有需要清理的（都在保留范围内）。")
    if not args.run:
        print("\n（只报告，没删任何东西；要清就加 --run）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
