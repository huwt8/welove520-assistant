#!/usr/bin/env python3
"""凭证存取（`access_token` 等账号信息）—— **脚本内不允许出现任何明文凭证**。

解析优先级（高 → 低）
--------------------
1. 显式参数（命令行 `--token` / 控制台输入框）
2. 环境变量（`LOVER_ACCESS_TOKEN`）
3. **当前账号**的 token（`config/accounts.json` → `active` 指向的那条）
4. 旧版单账号文件 `credentials.local.json`（**仅升级兜底**，首次启动会自动迁进账号表）
5. 报错退出（**不再有内置默认值**）

为什么以账号表为准（2026-10-18）
-------------------------------
一个账号 = 一套独立数据库。token 的前缀就是 `male_id`（`703687…-随机串`），
**看到 token 就知道该往哪个库写**；把 token 留在单独的 `credentials.local.json` 里，
会出现「token 是 A 号、库是 B 号」的串号状态。现在账号表同时管「是谁」和「用哪套库」，
两者不可能再分家。

`fv` 是客户端版本号（抓包值 `3091`），**不属于账号凭证**，按账号记一份、缺省回落到内置值。

⚠ `config/accounts.json` 含账号凭证：不要提交到版本库、不要外传。本模块只做读写，
   **不回显明文**（`describe()` 只给出掩码后的值）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
import accounts as accounts_mod  # noqa: E402
import paths  # noqa: E402

#: 旧版单账号凭证文件：**只读兼容**，新写入一律进 `config/accounts.json`
LEGACY_STORE = paths.LEGACY_CREDENTIALS_PATH

ENV_TOKEN = "LOVER_ACCESS_TOKEN"
ENV_FV = "LOVER_FV"
ENV_STORE = "LOVER_CREDENTIALS"
ENV_MP_TOKEN = "LOVER_MP_ACCESS_TOKEN"  # 小程序链路专用（可选）

DEFAULT_FV = "3091"  # 客户端版本号（非账号凭证）
TOKEN_KEY = "access_token"
MP_TOKEN_KEY = "mp_access_token"  # 小程序链路专用 token（可选）
FV_KEY = "fv"


def store_path() -> Path:
    """凭证的家：**账号表**（`config/accounts.json`）。

    保留这个名字是为了那些「提示用户去哪儿改」的文案（错误信息、弹窗）不用全改；
    真要逐字节看凭证文件的人，会被指到正确的那个文件上。
    """
    raw = os.environ.get(ENV_STORE)
    return Path(raw).expanduser() if raw else paths.ACCOUNTS_PATH


def _legacy_store() -> dict:
    """旧版 `credentials.local.json`（只在账号表里还没有 token 时兜底）。"""
    path = LEGACY_STORE
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return doc if isinstance(doc, dict) else {}


def load_store() -> dict:
    """当前账号的凭证。

    顺序：**当前账号记录** → 旧版单账号文件（升级兜底）→ 空。
    账号表是唯一真相；旧文件在第一次迁移之后就只是历史残留。
    """
    record = accounts_mod.resolve_active() or {}
    doc: dict = {}
    token = accounts_mod.normalize_token(record.get("token"))
    if token:
        doc[TOKEN_KEY] = token
    fv = str(record.get("fv") or "").strip()
    if fv:
        doc[FV_KEY] = fv
    mp_token = accounts_mod.normalize_token(record.get("mp_token"))
    if mp_token:
        doc[MP_TOKEN_KEY] = mp_token
    if token:
        return doc
    return _legacy_store()


def save_store(**values: object) -> dict:
    """写当前账号（值为 None / 空串 = 该键删除，但账号本身保留）。

    **粘了一个别的号的 token 就是换号**：账号 id 从 token 前缀解析，一旦与当前账号不同，
    直接把新号设为 active —— 库里存的 `male_id` 与 token 前缀必须对得上，否则会串号。
    """
    token = accounts_mod.normalize_token(values.get(TOKEN_KEY))
    fv = values.get(FV_KEY)
    mp_token = values.get(MP_TOKEN_KEY)

    current = accounts_mod.resolve_active() or {}
    current_id = str(current.get("id") or "")

    if token:
        new_id = accounts_mod.id_from_token(token)
        if not new_id:
            raise ValueError("认不出这个 token 的账号 id（应为 `<male_id>-<随机串>` 形状）")
        accounts_mod.upsert(new_id, token=token, fv=fv, mp_token=mp_token,
                            make_active=True)
        return load_store()

    # 只改 fv / mp token：写到当前账号上，不动 access_token
    if current_id:
        accounts_mod.upsert(current_id, fv=fv, mp_token=mp_token)
    return load_store()


def clear_store() -> bool:
    """清掉**当前账号**的 token（账号本身与数据库都保留）。"""
    record = accounts_mod.resolve_active()
    if not record:
        return False
    return accounts_mod.clear_token(str(record["id"]))



def mask(value: str | None, keep_head: int = 6, keep_tail: int = 4) -> str:
    """凭证脱敏：只留头尾，中间打码。短值整体打码。"""
    if not value:
        return ""
    text = str(value)
    if len(text) <= keep_head + keep_tail + 4:
        return "*" * len(text)
    return f"{text[:keep_head]}{'*' * 8}{text[-keep_tail:]}"


def _missing(what: str, env_name: str, hint: str) -> SystemExit:
    return SystemExit(
        f"\n✗ 缺少 {what}。三种给法（任选其一）：\n"
        f"  1) 命令行：{hint}\n"
        f"  2) 环境变量：set {env_name}=<值>      （PowerShell: $env:{env_name}=\"<值>\"）\n"
        f"  3) 本地凭证文件：{store_path()}\n"
        f'     内容形如 {{"{TOKEN_KEY}": "<值>", "{FV_KEY}": "3091"}}\n'
        "也可直接用可视化控制台填写并保存：python web_console.py\n"
    )


def resolve_token(explicit: str | None = None) -> str:
    """按优先级取 access_token；都没有则带指引退出（退出码 2）。"""
    for candidate, source in (
        (explicit, "命令行"),
        (os.environ.get(ENV_TOKEN), f"环境变量 {ENV_TOKEN}"),
        (load_store().get(TOKEN_KEY), f"凭证文件 {store_path()}"),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    raise _missing("access_token（账号会话凭证）", ENV_TOKEN, "--token <access_token>")


def resolve_mp_token(explicit: str | None = None) -> str:
    """小程序链路（mp/tree.welove520.com）用的 token。

    优先专用来源，取不到就回落到通用来源 —— 因为多数情况下两条链路共用同一个账号 token：
        1. 显式参数
        2. 环境变量 `LOVER_MP_ACCESS_TOKEN`
        3. 凭证文件 `mp_access_token`
        4. 通用解析（`LOVER_ACCESS_TOKEN` → `access_token`）
    """
    for candidate in (explicit, os.environ.get(ENV_MP_TOKEN), load_store().get(MP_TOKEN_KEY)):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return resolve_token()


def resolve_fv(explicit: str | None = None) -> str:
    """fv 不是凭证，缺省 3091。"""
    for candidate in (explicit, os.environ.get(ENV_FV), load_store().get(FV_KEY), DEFAULT_FV):
        if candidate is not None and str(candidate).strip():
            return str(candidate).strip()
    return DEFAULT_FV


def describe() -> dict:
    """给控制台用的状态摘要（**只回掩码，不回明文**）。"""
    store = load_store()
    record = accounts_mod.resolve_active() or {}
    account_id = str(record.get("id") or "")
    account_name = str(record.get("name") or "")
    token_env = os.environ.get(ENV_TOKEN)
    token_file = store.get(TOKEN_KEY)
    if token_env:
        source = f"环境变量 {ENV_TOKEN}"
        token = token_env
    elif token_file:
        source = f"账号 {account_name or account_id}"
        token = token_file
    else:
        source = "未设置"
        token = None
    mp_env = os.environ.get(ENV_MP_TOKEN)
    mp_file = store.get(MP_TOKEN_KEY)
    mp_token = mp_env or mp_file
    return {
        "token_set": bool(token),
        "token_masked": mask(token),
        "token_source": source,
        "mp_token_set": bool(mp_token),
        "mp_token_masked": mask(mp_token),
        "mp_token_source": (f"环境变量 {ENV_MP_TOKEN}" if mp_env else f"账号 {account_name or account_id}") if mp_token else "未设置（回落通用 token）",
        "fv": resolve_fv(),
        "store": str(store_path()),
        "store_exists": store_path().is_file(),
        "account_id": account_id,
        "account_name": account_name,
        "account_level": record.get("level"),
        "account_count": len(accounts_mod.accounts()),
    }


if __name__ == "__main__":
    import sys

    if sys.stdout is not None:  # pythonw 下 stdout 是 None，别炸

        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(describe(), ensure_ascii=False, indent=2))
