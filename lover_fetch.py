#!/usr/bin/env python3
"""恋人空间 · 发包取最新数据（`POST /v1/game/farm/panorama`）。

这是 `http/` 家族里**给看板用的唯一发包入口**：`welove520.py` 的「获取最新数据」
按钮与它的 `--fetch` 都走这里，避免签名/落盘/解析两处各写一套。

纪律（与 `lover_api.py` 头部一致）
--------------------------------
* **默认不发包**：只有显式调用 `fetch()` 才会产生网络请求（GUI 里对应「获取最新数据」
  按钮 + 二次确认；命令行对应 `--fetch`）。`plan()` 只算签名、只打印，**永不发包**。
* **单发不重试、不轮询、不并发**：失败就如实报，绝不背后重发。
* `--ts` 只用于复现历史样本；一旦要真发，超过 `MAX_SKEW` 秒即拒（`check_replay_guard`）。
* 凭证一律经 `credentials.resolve_token()`（命令行 > 环境变量 > `credentials.local.json`），
  本模块**不含任何明文凭证**；`plan()["request_text"]` 里的 token 已打码，只用于屏幕展示。

落盘格式（`data/responses/live/`，与 Reqable 抓包同构）
----------------------------------------------------
    [<毫秒时间戳>] request_sweet.api.welove520.com_message.txt
    [<毫秒时间戳>] response_sweet.api.welove520.com_message.txt

刻意写成**原始报文**（`HTTP/1.1 200 OK` + 响应头 + 空行 + body），这样：
* `welove520.load_document()` / `response_tables.py` 一行不改就能直接读；
* `load_request_meta()` 顺着 `response_` → `request_` 命名就能找回请求行；
* 出问题时拿这两个文件可以直接和抓包样本对照。

用法（命令行自测）
----------------
    python lover_fetch.py                  # 只打印将发出的请求（不发包）
    python lover_fetch.py --send           # 真发一次并落盘
    python lover_fetch.py --send --json    # 顺便打印响应 JSON
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog  # noqa: E402
import credentials  # noqa: E402
from lover_api import (  # noqa: E402
    BASE_URL,
    build_request_text,
    build_signed_body,
    check_replay_guard,
    post_raw,
    resolve_path,
    signing_payload,
)

ENDPOINT = "panorama"
HERE = Path(__file__).resolve().parent
import paths  # noqa: E402  （本软件的数据/配置都在 welove520 目录内）

PROJECT_ROOT = paths.APP_ROOT
LIVE_DIR = paths.LIVE_DIR
MSG_HOST = "sweet.api.welove520.com"        # 沿用抓包文件名里的 host 段
# 与抓包一致的业务参数（见 request_sweet.api.welove520.com_message.txt）
DEFAULT_PARAMS = {"obstacle_num": 999, "farm_new": 1, "farm_change_version": 2, "from": 0}
MAX_SKEW = 120.0                             # 显式 --ts 时的防重放窗口（秒）
DEFAULT_TIMEOUT = 20.0
KEEP_SETS = 50                               # live/ 里最多保留多少组请求+响应

# 只有我们自己生成的、严格符合命名规律的文件才允许被 prune 回收
LIVE_NAME_RE = re.compile(
    r"^\[(?P<ts>\d+)\] (?P<kind>request|response)_" + re.escape(MSG_HOST) + r"_message\.txt$"
)


def target_paths(ts: int, live_dir: Path | None = None) -> tuple[Path, Path]:
    """一次抓取对应的一对文件路径 → (request, response)。"""
    folder = Path(live_dir) if live_dir else LIVE_DIR
    stamp = f"[{int(ts)}]"
    return (
        folder / f"{stamp} request_{MSG_HOST}_message.txt",
        folder / f"{stamp} response_{MSG_HOST}_message.txt",
    )


def is_live_file(name: str) -> bool:
    """文件名是否属于「本模块生成的 live 报文」（prune 只认它）。"""
    return bool(LIVE_NAME_RE.match(name))


def build_params(extra: dict | None = None) -> dict:
    params = dict(DEFAULT_PARAMS)
    if extra:
        params.update({k: v for k, v in extra.items() if v is not None})
    return params


def plan(token: str | None = None, fv: str | None = None, params: dict | None = None,
         ts: int | None = None) -> dict:
    """**不发包**，只把「将要发出的这一次请求」算清楚（签名、URL、原文）。

    `request_text` 里的 access_token 已打码 —— 它只用于屏幕上的二次确认，
    真正发出去的是 `body`（含真 token，不落盘、不进日志）。
    """
    real_token = credentials.resolve_token(token)
    used_fv = credentials.resolve_fv(fv)
    body, body_params, used_ts = build_signed_body(ENDPOINT, build_params(params), real_token,
                                                   used_fv, ts)
    request_text = build_request_text(ENDPOINT, body)
    return {
        "endpoint": ENDPOINT,
        "path": resolve_path(ENDPOINT),
        "url": f"{BASE_URL}{resolve_path(ENDPOINT)}",
        "params": {k: v for k, v in body_params.items() if k != "access_token"},
        "body": body,
        "ts": used_ts,
        "signing_payload": signing_payload(ENDPOINT, body_params),
        "request_text": redact(request_text, real_token),
        "token_masked": credentials.mask(real_token),
        "token_source": credentials.describe()["token_source"],
        "fv": used_fv,
        "is_replay": ts is not None,
    }


def redact(text: str, secret: str | None) -> str:
    """把展示文本里的明文凭证换成掩码（屏幕可看、不可复制走）。"""
    if not secret:
        return text
    return text.replace(secret, credentials.mask(secret))


@dataclass
class FetchResult:
    """一次发包的全部产物（成功失败都返回，由调用方决定怎么报）。"""

    ok: bool = False
    status: int = 0
    ts: int = 0
    url: str = ""
    payload: str = ""
    request_text: str = ""
    response_text: str = ""
    elapsed_ms: int = 0
    response_path: Path | None = None
    request_path: Path | None = None
    doc: object | None = None
    error: str = ""
    messages: int = 0
    redacted_request: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def size(self) -> int:
        return len(self.payload.encode("utf-8"))

    def summary(self) -> str:
        """一行人类可读的结果摘要（GUI 状态行 / CLI 都用它，口径唯一）。"""
        if not self.ok:
            return f"✗ {self.error or '请求失败'}"
        bits = [f"HTTP {self.status}", f"{self.messages} 段",
                f"{self.size / 1024:.1f} KB", f"{self.elapsed_ms} ms"]
        if self.response_path:
            bits.append(f"已落盘 {self.response_path.name}")
        return " ｜ ".join(bits)


def prune_live(live_dir: Path | None = None, keep: int = KEEP_SETS) -> list[Path]:
    """只保留最近 keep 组 live 报文（严格按命名匹配，绝不碰别的文件）。"""
    folder = Path(live_dir) if live_dir else LIVE_DIR
    if not folder.is_dir():
        return []
    groups: dict[int, list[Path]] = {}
    for path in folder.iterdir():
        if not path.is_file():
            continue
        match = LIVE_NAME_RE.match(path.name)
        if not match:
            continue  # 不认识的文件一律不动
        groups.setdefault(int(match.group("ts")), []).append(path)
    removed: list[Path] = []
    for ts in sorted(groups, reverse=True)[max(0, int(keep)):]:
        for path in groups[ts]:
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                pass
    return removed


def fetch(token: str | None = None, fv: str | None = None, params: dict | None = None,
          timeout: float = DEFAULT_TIMEOUT, use_proxy: bool = False, ts: int | None = None,
          save: bool = True, live_dir: Path | None = None, keep: int = KEEP_SETS,
          pace_reason: str | None = None, force: bool = False,
          db_path: Path | None = None, record: bool = True) -> FetchResult:
    """**真发一次** `POST /v1/game/farm/panorama`（这是本模块唯一会发包的函数）。

    不重试、不轮询；网络异常直接向上抛（由调用方转成用户可读的提示）。

    **频率闸门**：`pace_reason` 给了就先去 `lover_pace.decide()` 问一次 —— 被拒绝**一个包都不发**，
    直接把拒绝原因塞进 `result.error`（调用方照常显示）。给它的取值见 `lover_pace.REASONS`
    （`startup` / `auto-due` / `manual` / `script` / `timer`）；`force=True` 只跳过
    「间隔 / 快照太新 / 退避」，**不跳**时·日配额与安静时段。

    **留痕**：真发的尝试（成功或失败）都写一条 `fetch_log`（节流器下次就是读它算频率）。
    本地被拒的那些**不写** —— 否则配额会被自己吃光。
    """
    started = time.time()
    prepared = plan(token=token, fv=fv, params=params, ts=ts)
    real_token = credentials.resolve_token(token)
    result = FetchResult(ts=prepared["ts"], url=prepared["url"],
                         redacted_request=prepared["request_text"],
                         extra={"params": prepared["params"]})

    # ---- 频率闸门：只有这里说「可以」才继续 ----
    store = None
    if pace_reason:
        import lover_db
        import lover_pace

        try:
            store = lover_db.Store(Path(db_path) if db_path else lover_db.DEFAULT_DB)
        except Exception as error:  # noqa: BLE001 —— 库打不开就别自动采集（宁可不动）
            result.error = (f"采集节流：本地库打不开（{type(error).__name__}: {error}）—— "
                            "读不到采集历史，拒绝发包")
            return result
        decision = lover_pace.decide(store, reason=pace_reason, force=force)
        result.extra["pace"] = decision.as_dict()
        if not decision.allowed:
            result.error = f"采集节流：{decision.message}"
            if store is not None:
                store.close()
            return result
        result.extra["pace_message"] = decision.message

    def _finish(ok: bool, note: str = "") -> None:
        """统一收尾：关库 + 留痕（成功/失败都记）。"""
        if not (record and store is not None):
            if store is not None:
                store.close()
            return
        try:
            import lover_pace

            code = result.extra.get("result") if isinstance(result.extra, dict) else None
            lover_pace.record(store, reason=pace_reason or "script", ok=ok,
                              http_status=str(result.status or ""),
                              result_code=code if isinstance(code, int) else None,
                              snapshot_id=None, duration_ms=result.elapsed_ms,
                              note=note, error=(result.error or "")[:200])
        except Exception:  # noqa: BLE001 —— 留痕失败不能影响本次结果
            pass
        store.close()

    # 显式给了 --ts 又要真发 → 说明是拿旧签名去打服务端，直接拒（防重放/防风控）
    check_replay_guard(prepared["ts"], ts is not None, MAX_SKEW)

    try:
        request_text, response_text, status, payload = post_raw(
            ENDPOINT, prepared["body"], timeout, use_proxy
        )
    except Exception as error:                     # 网络层异常：留痕后退给调用方
        result.elapsed_ms = int((time.time() - started) * 1000)
        result.error = f"{type(error).__name__}: {error}"
        _finish(False, note="网络异常")
        raise
    result.status = status
    result.payload = payload
    result.response_text = response_text
    result.request_text = redact(request_text, real_token)
    result.elapsed_ms = int((time.time() - started) * 1000)

    if status != 200:
        result.error = f"服务端返回 HTTP {status}：{payload[:200]}"
        _finish(False, note="HTTP 非 200")
        return result

    try:
        result.doc = json.loads(payload)
    except json.JSONDecodeError as exc:
        result.error = f"响应不是 JSON：{exc}"
        _finish(False, note="响应不是 JSON")
        return result

    if isinstance(result.doc, dict):
        messages = result.doc.get("messages")
        result.messages = len(messages) if isinstance(messages, list) else 0
        if result.doc.get("result") not in (None, 1):
            # result != 1 一般是会话失效（token 过期）之类，落盘也留着便于对照
            result.extra["result"] = result.doc.get("result")

    if save:
        request_path, response_path = target_paths(result.ts, live_dir)
        request_path.parent.mkdir(parents=True, exist_ok=True)
        request_path.write_text(request_text + "\n", encoding="utf-8")
        response_path.write_text(response_text + "\n", encoding="utf-8")
        result.request_path = request_path
        result.response_path = response_path
        prune_live(live_dir, keep)

    result.ok = True
    # 操作日志：panorama 的请求/响应也留档（正文进 journal，索引进 op_log）
    try:
        import lover_journal as journal

        journal.record(kind="panorama", action=f"取最新数据（{pace_reason or 'script'}）",
                       endpoint=f"/v1/game/farm/{ENDPOINT}", request_text=request_text,
                       response_text=response_text, status=status, payload=result.doc,
                       req_path=result.request_path or "", resp_path=result.response_path or "",
                       note=pace_reason or "")
    except Exception:  # noqa: BLE001 —— 日志失败不该影响取数
        pass
    _finish(True, note=f"HTTP {status}")
    return result


def summarize(doc: object) -> str:
    """把响应压成一行速览（给状态行用，与看板总览页口径一致）。"""
    catalog.get_catalog()
    if not isinstance(doc, dict):
        return "响应不是对象"
    messages = [m for m in (doc.get("messages") or []) if isinstance(m, dict)]
    base = next((m for m in messages if "gold_coin" in m or "name" in m), {}) or {}
    counts = []
    for key, label in (("fields", "农田"), ("obstacles", "障碍物"), ("orders", "订单")):
        value = next((m.get(key) for m in messages if isinstance(m.get(key), list)), None)
        if value is not None:
            counts.append(f"{label} {len(value)}")
    return " ｜ ".join(filter(None, [
        f"result={doc.get('result')}",
        f"{len(messages)} 段",
        f"Lv{base.get('level')}" if base.get("level") is not None else "",
        f"金币 {base.get('gold_coin')}" if base.get("gold_coin") is not None else "",
        *counts,
    ]))


def main() -> int:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="发包取 panorama 最新数据（默认只打印，不发）")
    parser.add_argument("--send", action="store_true", help="真的发一次（默认只打印请求）")
    parser.add_argument("--token", help="access_token；省略则读环境变量/当前账号的 token")
    parser.add_argument("--fv", help=f"fv 版本号（默认 {credentials.DEFAULT_FV}，非凭证）")
    parser.add_argument("--ts", type=int, help="显式毫秒时间戳（复现样本；配 --send 会被拒）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--use-proxy", action="store_true")
    parser.add_argument("--json", action="store_true", help="打印响应 JSON")
    parser.add_argument("--db", default=None, help="本地库路径（采集节流与留痕用）")
    parser.add_argument("--reason", default="script",
                        help="采集原因：startup / auto-due / manual / script / timer（默认 script）")
    parser.add_argument("--force", action="store_true",
                        help="人工强制：跳过间隔/快照太新/退避（**不跳**时·日配额与安静时段）")
    parser.add_argument("--no-pace", action="store_true",
                        help="完全不检查节流（只建议排障用；会照常留痕）")
    args = parser.parse_args()

    try:
        prepared = plan(token=args.token, fv=args.fv, ts=args.ts)
    except SystemExit as exc:
        print(str(exc))
        return 2
    print(f"URL        : {prepared['url']}")
    print(f"参数       : {prepared['params']}")
    print(f"凭证       : {prepared['token_masked']}（{prepared['token_source']}）")
    print(f"明文 d     : {prepared['signing_payload'][:160]}")
    print("---- 将发出的请求（token 已打码）----")
    print(prepared["request_text"])

    if not args.send:
        print("\n[dry-run] 未发送。确认后加 --send 真发一次。")
        return 0

    try:
        result = fetch(token=args.token, fv=args.fv, timeout=args.timeout,
                       use_proxy=args.use_proxy, ts=args.ts,
                       pace_reason=None if args.no_pace else args.reason,
                       force=bool(args.force),
                       db_path=Path(args.db) if args.db else None)
    except Exception as error:  # noqa: BLE001 —— CLI 兜底，转成人话
        print(f"\n✗ 请求失败：{type(error).__name__}: {error}")
        return 1

    print("---- 原始响应（前 600 字节）----")
    print(result.response_text[:600])
    print(f"\n{result.summary()}")
    if result.ok:
        print(f"速览：{summarize(result.doc)}")
        print(catalog.explain_payload(result.doc, top=10, title="配置表解析"))
    if args.json and result.payload:
        print("\n---- 完整响应 ----")
        print(result.payload)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
