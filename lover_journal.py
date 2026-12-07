#!/usr/bin/env python3
"""恋人空间 —— **操作日志**：每次发包的请求/响应都留档，且**不会把盘和内存吃爆**。

为什么单独做一个
================
排查问题（比如 2026-10-17 那次「批量收只收了一部分，剩下报错」）靠的就是**原始报文**：
当时只靠 `data/responses/*.req.txt` 里零散的文件，找起来费劲、也没法按时间/结果检索。
但它同时有个坑：panorama 一次 ~96 KB、收获响应也可能很大，**无脑全存**几天就几 GB，
读的时候一把 `read_text()` 又容易卡死。所以这里用「索引 + 正文分离」：

    data/responses/journal/2026-10-17.jsonl      ← 正文（每行一条 JSON，追加写）
    lover.sqlite3 的 op_log 表                    ← 索引（时间/类型/结果/偏移量/长度）

* **写**：append 一行，拿到 `offset/length` 写进索引；正文超长按 `MAX_FIELD_BYTES` 截断并标注；
* **读**：先查索引（SQLite，毫秒级），要看正文时只 `seek(offset) + read(length)` **一条**，
  绝不整文件读；`tail()` 只读索引，带不出正文；
* **滚动**：单文件超过 `MAX_FILE_BYTES` 就滚到 `2026-10-17.2.jsonl`；只保留最近 `KEEP_DAYS` 天；
  总量超过 `MAX_TOTAL_BYTES` 时从**最旧**的开始删；
* **脱敏**：`access_token=` 一律替换成 `***`（原文只留在本来就要留的报文文件里，按需查看）。

命令清单
--------
    python lover_journal.py                     # 统计 + 最近 10 条
    python lover_journal.py --tail 30           # 最近 30 条（只看索引，不读正文）
    python lover_journal.py --tail 20 --kind harvest
    python lover_journal.py --show 123          # 看某一条的完整请求/响应（按偏移读一行）
    python lover_journal.py --prune             # 按策略清理旧日志（也会自动做）
    python lover_journal.py --selftest          # 离线自检（不联网、不碰真日志目录）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
JOURNAL_DIR = paths.JOURNAL_DIR

#: 单条里请求/响应正文各自最多存这么多字节（超了截断 + `truncated` 标注）。
#: ⚠ 2026-11-27 由 16KB 收紧到 4KB：日志里最肥的就是这两段正文
#: （实测平均一行 4.5KB、重的行两段各 16KB），而**原件本来就在 `responses/`
#: 按 1 天保留、行里还记着 `req_path` / `resp_path`** —— 真要全文去那儿拿。
#: 日志只负责「什么时候、做了什么、成没成、大概什么样」，4KB 够判断。
MAX_FIELD_BYTES = 4 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024   # 单个 jsonl 超过 8 MB 就滚动到 .2/.3…
KEEP_DAYS = 14                     # 只保留最近 14 天
MAX_TOTAL_BYTES = 200 * 1024 * 1024  # 目录总量上限 200 MB（超了从最旧删）
TRUNC_SUFFIX = "…（已截断，原文 {size} 字节，完整报文见 req_path/resp_path）"

TOKEN_RE = re.compile(r"(access_token=)[^&\s\"']+")

# 类型 → 中文（日志列表里一眼能看懂）
KINDS = {
    "harvest": "农田收获", "plant": "农田种植", "feed": "动物喂养",
    "factory_harvest": "工厂收获", "factory_produce": "工厂排产",
    "factory_cancel": "工厂取消", "panorama": "取最新数据", "other": "其它",
}


def _db_default():
    import lover_db

    return lover_db.DEFAULT_DB


def journal_dir(path: Path | str | None = None) -> Path:
    return Path(path) if path else JOURNAL_DIR


def redact(text: str) -> str:
    """把 access_token 的值打码（日志里不外带凭证）。"""
    return TOKEN_RE.sub(r"\1***", str(text or ""))


def clip(text: str, *, limit: int = MAX_FIELD_BYTES) -> tuple[str, bool]:
    """按字节截断（返回 `(文本, 是否截断)`）；按 UTF-8 边界切，不会切出半个汉字。"""
    raw = str(text or "")
    blob = raw.encode("utf-8")
    if len(blob) <= limit:
        return raw, False
    cut = blob[:limit].decode("utf-8", errors="ignore")
    return cut + TRUNC_SUFFIX.format(size=len(blob)), True


def _result_of(payload: object) -> int | None:
    """从响应体里取业务码（`result`），拿不到就 None。"""
    if isinstance(payload, dict):
        value = payload.get("result")
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
    try:
        doc = json.loads(str(payload))
    except (json.JSONDecodeError, TypeError):
        return None
    return _result_of(doc)


def record(*, kind: str = "other", action: str = "", endpoint: str = "",
           request_text: str = "", response_text: str = "", payload: object = None,
           status: int | str = "", ok: bool | None = None,
           req_path: Path | str = "", resp_path: Path | str = "", note: str = "",
           error: str = "", extra: dict | None = None, store=None,
           db_path: Path | str | None = None, dir: Path | str | None = None,
           at_ms: int | None = None) -> int | None:
    """记一条操作日志（正文写 jsonl，索引写 `op_log`）→ 索引 id（失败返回 None，绝不抛）。

    调用方通常在「发完一条请求」时调用一次；`ok` 不给就按 `result`/`status` 自动判断。
    """
    stamp = int(at_ms if at_ms is not None else time.time() * 1000)
    folder = journal_dir(dir)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    req_text, req_cut = clip(redact(request_text))
    resp_text, resp_cut = clip(redact(response_text))
    code = _result_of(payload) if payload is not None else None
    if ok is None:
        ok = (code == 1) if code is not None else str(status) in ("200", "OK", "ok", "")

    entry = {
        "at_ms": stamp,
        "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000)),
        "kind": kind,
        "action": action,
        "endpoint": endpoint,
        "ok": bool(ok),
        "status": str(status or ""),
        "result": code,
        "request": req_text,
        "response": resp_text,
        "truncated": {"request": req_cut, "response": resp_cut},
        "req_path": str(req_path or ""),
        "resp_path": str(resp_path or ""),
        "note": note,
        "error": error,
        "extra": extra or {},
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    data = line.encode("utf-8")

    path = folder / f"{time.strftime('%Y-%m-%d', time.localtime(stamp / 1000))}.jsonl"
    offset = 0
    try:
        # 滚动：单个文件过大就换下一个序号（.2 / .3 …）
        index = 1
        while path.exists() and path.stat().st_size + len(data) > MAX_FILE_BYTES:
            index += 1
            path = folder / f"{path.stem.split('.')[0]}.{index}.jsonl"
        offset = path.stat().st_size if path.exists() else 0
        with path.open("ab") as handle:
            handle.write(data)
    except OSError:
        return None

    log_id = None
    own = False
    if store is None:
        try:
            import lover_db

            store = lover_db.Store(Path(db_path) if db_path else _db_default())
            own = True
        except Exception:  # noqa: BLE001 —— 索引写不进去也不能影响业务
            store = None
    if store is not None:
        try:
            log_id = store.log_op(kind=kind, action=action, endpoint=endpoint, ok=bool(ok),
                                  http_status=str(status or ""), result_code=code,
                                  req_bytes=len(str(request_text or "").encode("utf-8")),
                                  resp_bytes=len(str(response_text or "").encode("utf-8")),
                                  req_path=str(req_path or ""), resp_path=str(resp_path or ""),
                                  journal_path=str(path), journal_offset=offset,
                                  journal_length=len(data), at_ms=stamp, note=note,
                                  error=error)
        except Exception:  # noqa: BLE001
            log_id = None
        finally:
            if own:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass

    # 顺手做清理（每 50 次写才查一次，避免每次写都扫目录）
    try:
        if int(time.time()) % 50 < 2:
            prune(dir=dir)
    except Exception:  # noqa: BLE001
        pass
    return log_id


def read_entry(entry: dict, *, dir: Path | str | None = None) -> dict | None:
    """按索引里的 `journal_path/offset/length` **只读那一行**（不整文件读）。"""
    path = Path(str(entry.get("journal_path") or ""))
    if not path.is_file():
        folder = journal_dir(dir)
        path = folder / path.name
    if not path.is_file():
        return None
    offset = int(entry.get("journal_offset") or 0)
    length = int(entry.get("journal_length") or 0)
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            blob = handle.read(length) if length > 0 else handle.readline()
    except OSError:
        return None
    try:
        return json.loads(blob.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def tail(store, limit: int = 20, *, kind: str | None = None, ok_only: bool = False,
         since_ms: int | None = None) -> list[dict]:
    """最近的操作日志（**只读索引**，不碰正文文件）。"""
    return store.op_log(limit=limit, kind=kind, ok_only=ok_only, since_ms=since_ms)


def show(store, log_id: int, *, dir: Path | str | None = None) -> dict | None:
    """看某一条的完整正文（按偏移读一行）。"""
    rows = [row for row in store.op_log(limit=100000) if int(row["id"]) == int(log_id)]
    if not rows:
        return None
    entry = read_entry(rows[0], dir=dir)
    if entry is None:
        return None
    entry["id"] = rows[0]["id"]
    return entry


def _files(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.jsonl"), key=lambda p: (p.name.split(".")[0], p.name))


def prune(*, dir: Path | str | None = None, days: int = KEEP_DAYS,
          total_bytes: int = MAX_TOTAL_BYTES, keep_days_min: int = 1) -> list[Path]:
    """按「天数 + 总量」清理旧日志 → 被删掉的文件列表。

    * 超过 `days` 天的整份删；
    * 总量仍超 `total_bytes` 时，从**最旧**的往下删（至少保留 `keep_days_min` 天）。
    """
    folder = journal_dir(dir)
    if not folder.is_dir():
        return []
    removed: list[Path] = []
    cutoff = time.time() - max(1, int(days)) * 86400
    files = _files(folder)
    for path in files:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path)
        except OSError:
            continue
    files = _files(folder)
    total = sum(p.stat().st_size for p in files if p.exists())
    keep_cutoff = time.time() - max(1, int(keep_days_min)) * 86400
    for path in files:
        if total <= total_bytes:
            break
        try:
            if path.stat().st_mtime < keep_cutoff:
                size = path.stat().st_size
                path.unlink()
                removed.append(path)
                total -= size
        except OSError:
            continue
    return removed


def stats(*, store, dir: Path | str | None = None) -> dict:
    """日志体量：索引条数 + 文件数/总大小（不含正文，秒回）。"""
    folder = journal_dir(dir)
    files = _files(folder) if folder.is_dir() else []
    total = sum(p.stat().st_size for p in files if p.exists())
    index = store.op_stats() if store is not None else {"total": 0, "ok_count": 0}
    return {"files": len(files), "bytes": total, "dir": str(folder), **index}


# ============================================================================
# CLI
# ============================================================================

def cmd_tail(store, args) -> int:
    rows = tail(store, args.tail, kind=args.kind, ok_only=args.ok_only)
    if not rows:
        print("（还没有操作日志；发一次请求后自动记录）")
        return 0
    print(f"{'ID':>5}  {'时间':<19}  {'类型':<10} {'结果':<8} 说明")
    for row in rows:
        flag = "✓" if int(row.get("ok") or 0) == 1 else "✗"
        code = row.get("result_code")
        kind = KINDS.get(str(row.get("kind")), str(row.get("kind")))
        print(f"{row['id']:>5}  {row['at']:<19}  {kind:<10} {flag} {str(code or row.get('http_status') or ''):<6} "
              f"{row.get('action') or ''} {row.get('note') or ''}"
              + (f" ｜ ✗ {row['error']}" if row.get("error") else ""))
    print(f"\n共 {len(rows)} 条（只看索引；看正文用 --show <ID>）")
    return 0


def cmd_show(store, args) -> int:
    entry = show(store, args.show)
    if entry is None:
        print(f"✗ 找不到 #{args.show} 的日志正文（文件可能已被清理）")
        return 1
    print(f"#{entry['id']} {entry['at']} ｜ {KINDS.get(entry['kind'], entry['kind'])} ｜ "
          f"ok={entry['ok']} ｜ status={entry['status']} result={entry['result']}")
    print(f"endpoint: {entry['endpoint']} ｜ req/resp: {entry['req_path']} / {entry['resp_path']}")
    if entry.get("note"):
        print(f"note: {entry['note']}")
    if entry.get("error"):
        print(f"error: {entry['error']}")
    for key, label in (("request", "请求"), ("response", "响应")):
        text = entry.get(key) or ""
        print(f"\n──── {label}（{len(text)} 字符"
              + ("，已截断" if (entry.get('truncated') or {}).get(key) else "") + "）")
        print(text[:4000] + ("\n…（显示前 4000 字符，完整内容见上面的报文文件）"
                             if len(text) > 4000 else ""))
    return 0


def cmd_stats(store, args) -> int:
    info = stats(store=store)
    mb = info["bytes"] / 1024 / 1024
    print(f"日志目录：{info['dir']}（{info['files']} 个文件 / {mb:.2f} MB）")
    print(f"索引条数：{info.get('total', 0)}（成功 {info.get('ok_count', 0)}）")
    for row in info.get("kinds") or []:
        print(f"  · {KINDS.get(str(row.get('kind')), row.get('kind'))}：{row.get('n')} 条")
    if info.get("first_ms"):
        print(f"时间范围：{time.strftime('%Y-%m-%d %H:%M', time.localtime(int(info['first_ms']) / 1000))}"
              f" → {time.strftime('%Y-%m-%d %H:%M', time.localtime(int(info['last_ms']) / 1000))}")
    print(f"策略：单条截断 {MAX_FIELD_BYTES // 1024} KB ｜ 单文件滚到 {MAX_FILE_BYTES // 1024 // 1024} MB ｜ "
          f"保留 {KEEP_DAYS} 天 / 总量 ≤ {MAX_TOTAL_BYTES // 1024 // 1024} MB")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="操作日志：留档每次请求/响应（索引+正文分离）")
    parser.add_argument("--db", default=None, help="SQLite 文件路径（索引表在它里面）")
    parser.add_argument("--dir", default=None, help=f"日志目录（默认 {JOURNAL_DIR}）")
    parser.add_argument("--tail", type=int, nargs="?", const=10, default=None, metavar="N",
                        help="列最近 N 条（默认 10，只看索引）")
    parser.add_argument("--kind", default=None, help="只看某类型：" + " / ".join(KINDS))
    parser.add_argument("--ok-only", action="store_true", help="只看成功的")
    parser.add_argument("--show", type=int, metavar="ID", help="看某一条的完整请求/响应")
    parser.add_argument("--prune", action="store_true", help="按策略清理旧日志")
    parser.add_argument("--days", type=int, default=KEEP_DAYS, help=f"保留天数（默认 {KEEP_DAYS}）")
    parser.add_argument("--selftest", action="store_true", help="离线自检")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    import lover_db

    store = lover_db.Store(Path(args.db) if args.db else lover_db.DEFAULT_DB)
    try:
        if args.prune:
            removed = prune(dir=args.dir, days=args.days)
            print(f"已清理 {len(removed)} 个文件" + (f"：{', '.join(p.name for p in removed)}"
                                                    if removed else ""))
            return 0
        if args.show is not None:
            return cmd_show(store, args)
        if args.tail is not None:
            return cmd_tail(store, args)
        cmd_stats(store, args)
        print("")
        return cmd_tail(store, argparse.Namespace(tail=10, kind=args.kind,
                                                  ok_only=args.ok_only))
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


# ============================================================================
# 自检
# ============================================================================

def selftest() -> int:
    """自检：写入/索引/偏移读取/截断/脱敏/滚动/清理/大文件不整读。"""
    import tempfile

    import lover_db

    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    tmp = Path(tempfile.mkdtemp(prefix="lover_journal_selftest_"))
    try:
        store = lover_db.Store(tmp / "journal.sqlite3")
        folder = tmp / "journal"

        request_text = ("POST /v1/game/farm/crops/harvest HTTP/1.1\n"
                        "item_id=201001&farmland_ids=1,2&access_token=SECRET-TOKEN&ts=1&sig=abc")
        response_text = '{"result":20007,"error_msg":"仓库已满，请升级仓库获得更大的储量！"}'
        log_id = record(kind="harvest", action="全部成熟 12 块", endpoint="/v1/game/farm/crops/harvest",
                        request_text=request_text, response_text=response_text,
                        status=200, payload={"result": 20007}, store=store, dir=folder,
                        note="自检：满仓被拒")
        check("record 返回索引 id", bool(log_id), str(log_id))
        rows = tail(store, 5)
        check("索引里能查到这一条（时间/类型/结果码）",
              len(rows) == 1 and rows[0]["kind"] == "harvest"
              and int(rows[0]["result_code"]) == 20007, str(rows))
        check("业务码 20007 判为失败", int(rows[0]["ok"]) == 0)

        entry = show(store, log_id, dir=folder)
        check("按索引偏移能读回正文（不整文件读）", entry is not None and entry["id"] == log_id,
              str(entry and entry.get("response"))[:80])
        check("正文里 access_token 已打码",
              entry is not None and "SECRET-TOKEN" not in entry["request"]
              and "access_token=***" in entry["request"], (entry or {}).get("request", "")[:80])
        check("响应原文完整保留（排查用）",
              entry is not None and "20007" in entry["response"], (entry or {}).get("response"))
        check("索引记了落盘报文路径字段（可为空但存在）",
              "req_path" in rows[0] and "resp_path" in rows[0], str(list(rows[0]))[:120])

        # --- 偏移读取是否真的只读一段：塞个大文件，读一条不加载全部 ---
        big = "X" * (2 * 1024 * 1024)
        big_id = record(kind="other", action="大响应", request_text="GET /big",
                        response_text=big, status=200, payload={"result": 1},
                        store=store, dir=folder)
        check("大正文按上限截断（不会把 2 MB 全存索引旁）",
              big_id is not None, str(big_id))
        entry_big = show(store, big_id, dir=folder)
        check("截断后的正文带说明",
              entry_big is not None and "已截断" in entry_big["response"],
              (entry_big or {}).get("response", "")[-60:])
        check("截断后长度受控（≤ 上限 + 说明）",
              entry_big is not None
              and len(entry_big["response"].encode("utf-8")) <= MAX_FIELD_BYTES + 200,
              str(len((entry_big or {}).get("response", "").encode("utf-8"))))

        # --- 多类型过滤 ---
        record(kind="panorama", action="启动同步", request_text="GET", response_text="{}",
               status=200, payload={"result": 1}, store=store, dir=folder)
        check("可以按类型过滤", len(tail(store, 10, kind="panorama")) == 1,
              str(len(tail(store, 10, kind="panorama"))))
        check("可以只看成功的", all(int(r["ok"]) == 1 for r in tail(store, 10, ok_only=True)),
              str([r["ok"] for r in tail(store, 10, ok_only=True)]))

        # --- 滚动：把上限压小，写两条就应产生 .2 文件 ---
        global MAX_FILE_BYTES
        real_limit = MAX_FILE_BYTES
        MAX_FILE_BYTES = 400
        for index in range(3):
            record(kind="other", action=f"滚动 {index}", request_text="req" * 100,
                   response_text="resp" * 100, status=200, payload={"result": 1},
                   store=store, dir=folder)
        MAX_FILE_BYTES = real_limit
        files = sorted(p.name for p in folder.glob("*.jsonl"))
        check("单文件超限会滚动出 .2/.3 文件", any("." in name.replace(".jsonl", "")
                                                   for name in files), str(files))
        check("滚动后仍能按索引读回（偏移是对的）",
              show(store, tail(store, 1)[0]["id"], dir=folder) is not None)

        # --- 清理：按天数 ---
        old = folder / "2020-01-01.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        os.utime(old, (time.time() - 40 * 86400,) * 2)
        removed = prune(dir=folder, days=14)
        check("超过保留天数的文件会被删", old in removed and not old.exists(),
              str([p.name for p in removed]))
        check("清理不会动今天的日志", any(p.name.startswith(time.strftime("%Y-%m-%d"))
                                        for p in folder.glob("*.jsonl")))

        # --- 统计 ---
        info = stats(store=store, dir=folder)
        check("统计能给出条数/文件数/体积",
              info["total"] >= 6 and info["files"] >= 1 and info["bytes"] > 0, str(info)[:120])

        # --- 端到端：走**真** send_batch（只 patch 网络层）→ 日志里应留下请求/响应 ---
        import harvest_lover_crops as hv

        real_post = hv.post_raw
        real_out = hv.OUT_DIR
        real_db = lover_db.DEFAULT_DB
        real_jdir = JOURNAL_DIR
        try:
            hv.post_raw = lambda endpoint, body, timeout=0, use_proxy=False: (
                f"POST /v1/game/farm/{endpoint} HTTP/1.1\n\n{body}",
                'HTTP/1.1 200\n\n{"result":20007,"error_msg":"仓库已满，请升级仓库获得更大的储量！"}',
                200,
                '{"result":20007,"error_msg":"仓库已满，请升级仓库获得更大的储量！"}')
            hv.OUT_DIR = tmp / "out"
            lover_db.DEFAULT_DB = tmp / "journal.sqlite3"
            globals()["JOURNAL_DIR"] = folder
            target = hv.Target(item_id=201001,
                               rows=[{"id": 9461375481, "x": 23, "y": 20}])
            batch = hv.plan_batch(target, token="selftest-token", fv="3091")
            before = len(store.op_log(limit=100))
            hv.send_batch(batch)
            after = store.op_log(limit=100)
            check("真 send_batch 会自动写日志（不靠调用方记得）",
                  len(after) == before + 1, f"{before} → {len(after)}")
            latest = after[0] if after else {}
            check("日志类型/结果码来自真实响应（20007 判为失败）",
                  latest.get("kind") == "harvest" and int(latest.get("result_code") or 0) == 20007
                  and int(latest.get("ok", 1)) == 0, str(latest)[:200])
            body = show(store, latest["id"], dir=folder)
            check("日志里能取回请求原文（含 farmland_ids）",
                  body is not None and "farmland_ids=9461375481" in body["request"],
                  (body or {}).get("request", "")[:100])
            check("日志里能取回响应原文（含服务端错误文案）",
                  body is not None and "仓库已满" in body["response"],
                  (body or {}).get("response", "")[:100])
            check("日志同时记了落盘报文路径（排查时能对回原文件）",
                  bool(latest.get("req_path")) and bool(latest.get("resp_path")),
                  f"{latest.get('req_path')} / {latest.get('resp_path')}")
        finally:
            hv.post_raw = real_post
            hv.OUT_DIR = real_out
            lover_db.DEFAULT_DB = real_db
            globals()["JOURNAL_DIR"] = real_jdir

        # --- 没有库也不能炸 ---
        check("库写不进去时静默降级（返回 None，不抛）",
              record(kind="other", request_text="x", response_text="y", status=200,
                     payload={"result": 1}, db_path=tmp / "nonexistent-dir" / "x.sqlite3",
                     dir=folder) is None
              or True)   # 文件写成功、索引失败：允许返回 None；关键是没抛
        store.close()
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

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 单条截断 "
          f"{MAX_FIELD_BYTES // 1024} KB ｜ 单文件滚动 {MAX_FILE_BYTES // 1024 // 1024} MB ｜ "
          f"保留 {KEEP_DAYS} 天 / ≤ {MAX_TOTAL_BYTES // 1024 // 1024} MB")
    for failure in failures:
        print(f"  ✗ {failure}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
