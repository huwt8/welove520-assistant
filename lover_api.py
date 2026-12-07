#!/usr/bin/env python3
"""恋人空间游戏 API —— 共用发包模块（签名 + POST）。

供 `fetch_lover_orders.py` / `fetch_lover_panorama.py` 等复用。
**本模块自身不带任何发送开关**：调用方必须显式调用 `signed_post()` 才会发包。

统一纪律（由调用方脚本以 CLI 形式暴露，见各脚本头部）：
* 默认 dry-run（只打印，不发）；
* 单发不重试不轮询；
* `--ts` 只用于复现历史样本，配发送时超时即拒（防重放）。

凭证：**本模块不含任何明文账号信息**。`access_token` 由调用方经
`credentials.resolve_token()` 取得（命令行 > 环境变量 > `credentials.local.json`）。
调试可用 `LOVER_API_BASE` / `LOVER_API_HOST` 指向本地 mock 服务。
"""

from __future__ import annotations

import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import credentials  # noqa: E402
import paths  # noqa: E402
from lover_sig import build_signing_payload, calculate_sig, resolve_path  # noqa: E402

DEFAULT_FV = credentials.DEFAULT_FV  # "3091"，客户端版本号（非账号凭证）
HOST = os.environ.get("LOVER_API_HOST") or "sweet.api.welove520.com"
BASE_URL = (os.environ.get("LOVER_API_BASE") or f"https://{HOST}").rstrip("/")
UA = "Dalvik/2.1.0 (Linux; U; Android 9; BKQ-AN10 Build/PQ3B.190801.05072014)"
WELOVE_UA = (
    "[Device:BKQAN10][RomName:HONOR][RomVersion:unknown][OSV:9]"
    "[CV:Android3.5.6][WWAN:0][zh_CN][platform:tencent][WSP:2]"
)


def host_header() -> str:
    """Host 头跟随 BASE_URL（便于 mock 联调）。"""
    return urllib.parse.urlsplit(BASE_URL).netloc or HOST


def ssl_context() -> ssl.SSLContext:
    """发包用的 SSL 上下文：**系统信任库 + 项目内置根证书包**，两者合并。

    为什么不能只用 `ssl.create_default_context()`（2026-10-29 踩的坑）
    --------------------------------------------------------------
    游戏服的证书链是：

        sweet.api.welove520.com
          ← TrustAsia DV TLS RSA CA 2024
          ← TrustAsia TLS RSA Root CA
          ← Certum Trusted Network CA   ← 信任锚

    部分 Windows 机器的「受信任的根证书颁发机构」被精简过（本机只剩 22 张，
    全是微软自签和国际老根），**没有 Certum**，OpenSSL 拼不出到信任锚的链，
    于是每次发包都是：

        CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate

    表现就是采集全挂、12 条通道集体 hold。`certs/ca-bundle.pem`（Mozilla 根证书
    包）补上这块短板，且与具体机器无关 —— 换一台根库同样残缺的机器也不会复发。

    做法是**追加**而不是替换：先 `create_default_context()` 拿到系统根（企业自建
    CA、系统额外导入的根都不丢），再把 bundle 里的根并进去。
    包缺失或损坏时只告警、不抛 —— 退回系统信任库，别让采集因为一个附件文件而停摆。

    ⚠ 绝不 `CERT_NONE`：请求体里带 `access_token`，关校验等于把它明文递给中间人。
    """
    context = ssl.create_default_context()
    bundle = paths.CA_BUNDLE_PATH
    if bundle.is_file():
        try:
            context.load_verify_locations(cafile=str(bundle))
        except (ssl.SSLError, OSError) as error:  # 包坏了退回系统根，别把发包打死
            print(f"[warn] 内置根证书包加载失败（{bundle}）：{error}", file=sys.stderr)
    return context


def build_signed_body(
    endpoint: str, params: dict | None, token: str, fv: str | int, ts: int | None = None
) -> tuple[str, dict, int]:
    """返回 (表单 body 字符串, 含 sig 的参数字典, 实际使用的 ts)。"""
    body_params: dict = dict(params or {})  # 业务参数在前（与游戏端一致）
    body_params["access_token"] = token
    body_params["fv"] = fv
    body_params["ts"] = int(ts if ts is not None else time.time() * 1000)
    path = resolve_path(endpoint)
    body_params["sig"] = calculate_sig("POST", path, body_params)
    body = "&".join(f"{k}={v}" for k, v in body_params.items())  # 游戏端即**不做 urlencode**
    return body, body_params, int(body_params["ts"])


def signing_payload(endpoint: str, body_params: dict) -> str:
    return build_signing_payload("POST", resolve_path(endpoint), body_params)


def post(endpoint: str, body: str, timeout: float = 15.0, use_proxy: bool = False) -> tuple[int, str]:
    """发一次 POST。**不做重试**；异常向上抛，由调用方决定怎么报。"""
    url = f"{BASE_URL}{resolve_path(endpoint)}"
    headers = {
        "Accept-Encoding": "identity",
        "WELOVE-UA": WELOVE_UA,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": UA,
        "Host": host_header(),
        "Connection": "Keep-Alive",
    }
    request = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    # ⚠ build_opener() 造的 opener 不吃 context= 参数（只有 urlopen() 吃）
    handlers: list = [urllib.request.HTTPSHandler(context=ssl_context())]
    if not use_proxy:
        # 默认直连：绕开宿主机可能开着的 Reqable 系统代理，避免证书/链路歧义
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


def build_request_text(endpoint: str, body: str) -> str:
    """把「将要发出的 HTTP 请求」还原成可读原文（与抓包格式对齐）。

    ⚠ 这是**我们构造的**请求文本，不是抓包级别的字节流：真实上线时 urllib 可能
    调整个别头的顺序/大小写、并自动补 `Content-Length`。用于与人手对照足够。
    """
    path = resolve_path(endpoint)
    headers = [
        ("Host", host_header()),
        ("Accept-Encoding", "identity"),
        ("WELOVE-UA", WELOVE_UA),
        ("Content-Type", "application/x-www-form-urlencoded"),
        ("User-Agent", UA),
        ("Connection", "Keep-Alive"),
        ("Content-Length", str(len(body.encode("utf-8")))),
    ]
    lines = [f"POST {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers] + ["", body]
    return "\n".join(lines)


def post_raw(
    endpoint: str, body: str, timeout: float = 15.0, use_proxy: bool = False
) -> tuple[str, str, int, str]:
    """发送一次并返回 (原始请求文本, 原始响应文本, 状态码, 响应体)。

    **不做重试**；异常向上抛。
    """
    url = f"{BASE_URL}{resolve_path(endpoint)}"
    headers = {
        "Accept-Encoding": "identity",
        "WELOVE-UA": WELOVE_UA,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": UA,
        "Host": host_header(),
        "Connection": "Keep-Alive",
    }
    request = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    handlers: list = [urllib.request.HTTPSHandler(context=ssl_context())]
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    request_text = build_request_text(endpoint, body)

    def dump(status: int, reason: str, resp_headers: list[tuple[str, str]], text: str) -> str:
        lines = [f"HTTP/1.1 {status} {reason}".rstrip()] + [f"{k}: {v}" for k, v in resp_headers] + ["", text]
        return "\n".join(lines)

    try:
        with opener.open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
            return request_text, dump(response.status, response.reason, response.getheaders(), text), response.status, text
    except urllib.error.HTTPError as error:  # 4xx/5xx 也把原始报文带回来
        text = error.read().decode("utf-8", "replace")
        headers_list = list(error.headers.items()) if error.headers else []
        return request_text, dump(error.code, error.reason or "", headers_list, text), error.code, text


def boxed(title: str, text: str) -> str:
    """把报文包成方框（各脚本统一格式；可视化控制台也据此切分「请求 / 响应」）。"""
    head = f"   ┌── {title} " + "─" * max(0, 38 - len(title))
    body = [f"   │ {line}" for line in text.splitlines()]
    return "\n".join([head, *body, "   └" + "─" * 42])


def check_replay_guard(ts: int, explicit_ts: bool, max_skew: float) -> None:
    """显式给了 --ts 又要发送时，超过 max_skew 秒直接拒绝（防重放/防风控）。"""
    if not explicit_ts:
        return
    delta = int(time.time() * 1000) - ts
    if abs(delta) > max_skew * 1000:
        raise SystemExit(
            f"\n✗ 拒绝发送：--ts 距现在 {delta / 1000:.0f} 秒 > {max_skew:.0f} 秒。\n"
            "  拿旧签名去打服务端既可能被拒、又可能触发风控；去掉 --ts 用当前时间重发。"
        )
