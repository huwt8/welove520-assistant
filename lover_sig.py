#!/usr/bin/env python3
"""恋人空间发包 sig 算法 —— 已用真实抓包样本 5/5 复现（见 reports/lover-sig-algorithm.md）。

算法来源（设备端 bundle `assets/main/index.js`，`cc.engine.util.calculateSig`）：
    n.ts = new Date().getTime();                       # 时间戳并入参数
    a = [ (对象/数组 ? JSON.stringify(v) : v) + "=" + k for k in n if k != "sig" ]
    a.sort();                                          # JS 默认排序（按 UTF-16 码元）
    d = METHOD.toUpperCase() + "&" + path + "&" + ";".join(a) + ";"
    g = PREFIX_CHARS + unescape(encodeURIComponent(d)) + SUFFIX_CHARS   # 逐字符 → 单字节
    sig = MD5(g)                                       # 32 位小写 hex

两个 8 字节常量（字符码数组，按 latin1 字节落地）：
    PREFIX = [36, 250, 199, 34, 9, 236, 102, 39]
    SUFFIX = [51, 148, 160, 224, 43, 59, 156, 105]

⚠ 边界：本算法**已验证于 `/v1/game/farm/` 命名空间**（农场游戏 API，桌面版自动化产生的
全部抓包流量都属此namespace）。主包 UI 自有 API（Java `rxnetwork` / `network.b.d`）是另一条
独立链路，尚未取得流量样本验证 —— 用前先按同一方法核验。

用法：
    python lover_sig.py --selftest                     # 跑回归样本（外置样本库）
    python lover_sig.py --endpoint gardennest/fulltips --access-token <ACCESS_TOKEN>
    python lover_sig.py --path /v1/game/farm/flowerbush/clean --method POST \
        --param id=9465998637 --param item_id=108001 --param rainbow_coin=0

凭证：`--access-token` 可省略 —— 会依次读环境变量 `LOVER_ACCESS_TOKEN`、
     同目录 `credentials.local.json`（见 credentials.py）。**本文件不含任何明文凭证**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import credentials  # noqa: E402

# 字符码数组 → latin1 字节（与设备端 String.fromCharCode(...) 后逐字符取单字节一致）
PREFIX = bytes([36, 250, 199, 34, 9, 236, 102, 39])
SUFFIX = bytes([51, 148, 160, 224, 43, 59, 156, 105])

FARM_PATH_PREFIX = "/v1/game/farm/"
DEFAULT_METHOD = "POST"


def normalize_path(raw: str) -> str:
    """容错：Git Bash/MSYS 会把 `/v1/...` 这类参数转换成 Windows 路径。

    例：--path /v1/game/farm/order/query 在 Git Bash 里可能变成
        D:/Program Files/.../PortableGit/v1/game/farm/order/query
    这里从 `/v1/` 或 `/api/` 处切回来（Windows 下也可加 MSYS_NO_PATHCONV=1 规避）。
    """
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    for marker in ("/v1/", "/api/"):
        idx = raw.find(marker)
        if idx >= 0:
            return raw[idx:]
    return raw


def resolve_path(endpoint_or_path: str) -> str:
    """把「接口名」或「完整路径」统一成签名用的路径。

    先做 MSYS 容错归一化，**再**判断是否需要补 `/v1/game/farm/` 前缀
    （顺序反了会把已带前缀的路径又拼一次）。
    """
    path = normalize_path(endpoint_or_path)
    if path.startswith("/"):
        return path
    return FARM_PATH_PREFIX + path


def js_str(value: object) -> str:
    """复刻 JS 的字符串拼接语义（数字/布尔/null 的 toString）。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_signing_payload(method: str, path: str, params: dict) -> str:
    """构造被哈希的明文串 d（= METHOD&path&值=键;…; ）。"""
    parts: list[str] = []
    for key, value in params.items():
        if key == "sig":
            continue
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        else:
            rendered = js_str(value)
        parts.append(f"{rendered}={key}")
    parts.sort()  # JS 默认 sort：按 UTF-16 码元序 —— 与 Python 对 ASCII 的码点序一致
    return f"{method.upper()}&{path}&{';'.join(parts)};"


def calculate_sig(method: str, path: str, params: dict) -> str:
    """返回 32 位小写 hex 签名。params 里若含 sig 会被忽略。"""
    payload = build_signing_payload(method, path, params)
    # unescape(encodeURIComponent(d)) 的语义 = d 的 UTF-8 字节逐字节落成字符
    digest_input = PREFIX + payload.encode("utf-8") + SUFFIX
    return hashlib.md5(digest_input).hexdigest()


def sign_farm_request(
    endpoint: str,
    params: dict | None = None,
    *,
    access_token: str | None = None,
    open_id: str | None = None,
    fv: int | str = 3091,
    ts_ms: int | None = None,
    method: str = DEFAULT_METHOD,
) -> dict:
    """按设备端 `http.sendRequest` 的流程产出完整表单参数（含 ts 与 sig）。

    与设备端一致：open_id 存在且启用时用 open_id，否则用 access_token。
    """
    body: dict = dict(params or {})
    if open_id:
        body["open_id"] = open_id
    elif access_token:
        body["access_token"] = access_token
    else:
        raise ValueError("必须给 access_token 或 open_id 之一")
    body["fv"] = fv
    body["ts"] = int(ts_ms if ts_ms is not None else time.time() * 1000)
    path = resolve_path(endpoint)
    body["sig"] = calculate_sig(method, path, body)
    return body


# --- 本地回归样本库（**外置**：脚本内不留任何明文凭证） ---
import paths  # noqa: E402

SAMPLES_FILE = paths.SAMPLES_PATH


def load_samples() -> list[tuple[str, dict, str]]:
    """读回归样本，返回 [(path, params, expected_sig)]。

    样本文件默认同目录 `samples.local.json`，可用环境变量 `LOVER_SAMPLES` 覆盖。
    文件里只存**一份** `access_token`，逐条注入 params —— 脚本本身零凭证。
    """
    path = Path(os.environ.get("LOVER_SAMPLES") or SAMPLES_FILE)
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    token = doc.get("access_token")
    out: list[tuple[str, dict, str]] = []
    for item in doc.get("samples") or []:
        params = dict(item.get("params") or {})
        if token and "access_token" not in params:
            params["access_token"] = token
        out.append((item["path"], params, item["sig"]))
    return out


def selftest() -> int:
    samples = load_samples()
    if not samples:
        print(
            f"✗ 找不到回归样本库：{Path(os.environ.get('LOVER_SAMPLES') or SAMPLES_FILE)}\n"
            "  自检需要它（16 条真实抓包样本）。可设 LOVER_SAMPLES 指向你自己的样本文件。\n"
            "  注意：缺样本只影响自检，签名算法本身不受影响。"
        )
        return 2
    ok = 0
    for path, params, expected in samples:
        got = calculate_sig(DEFAULT_METHOD, path, params)
        flag = "MATCH" if got == expected else "FAIL "
        print(f"{flag} {path}")
        if got != expected:
            print(f"      expect={expected}\n      got   ={got}")
            print(f"      d = {build_signing_payload(DEFAULT_METHOD, path, params)}")
        else:
            ok += 1
    print(f"\n{ok}/{len(samples)} 匹配")
    return 0 if ok == len(samples) else 1


def main() -> None:
    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="恋人空间发包 sig 计算器（农场 namespace，已双样本验证）")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--endpoint", help=f"相对路径（自动加 {FARM_PATH_PREFIX}），如 gardennest/fulltips")
    parser.add_argument("--path", help="完整签名路径（覆盖 --endpoint）")
    parser.add_argument("--method", default=DEFAULT_METHOD)
    parser.add_argument("--access-token", help="access_token；省略则读环境变量/本地凭证文件")
    parser.add_argument("--open-id", help="open_id（与 access_token 二选一；给出则优先用它）")
    parser.add_argument("--fv", help=f"fv 版本号（默认 {credentials.DEFAULT_FV}，非凭证）")
    parser.add_argument("--ts", type=int, help="毫秒时间戳；缺省用当前时间")
    parser.add_argument("--param", action="append", default=[], help="业务参数 k=v，可多次")
    args = parser.parse_args()

    if args.selftest:
        raise SystemExit(selftest())
    if not (args.endpoint or args.path):
        parser.error("需要 --endpoint 或 --path（或用 --selftest）")

    params: dict = {}
    for item in args.param:
        if "=" not in item:
            parser.error(f"--param 需要 k=v 形式：{item}")
        k, v = item.split("=", 1)
        params[k] = int(v) if v.lstrip("-").isdigit() else v

    access_token = None if args.open_id else credentials.resolve_token(args.access_token)
    body = sign_farm_request(
        args.path or args.endpoint,
        params,
        access_token=access_token,
        open_id=args.open_id,
        fv=credentials.resolve_fv(args.fv),
        ts_ms=args.ts,
        method=args.method,
    )
    path = resolve_path(args.path or args.endpoint)
    body_str = "&".join(f"{k}={v}" for k, v in body.items())
    print(f"path  : {path}")
    print(f"d     : {build_signing_payload(args.method, path, body)}")
    print(f"body  : {body_str}")
    print(f"sig   : {body['sig']}")
    print("（只计算，不发送）")


if __name__ == "__main__":
    main()
