#!/usr/bin/env python3
"""账号注册表：**一个账号 = 一个 id = 一套独立的数据库与报文目录**。

为什么不再「复制程序目录」
--------------------------
2026-10-18 之前的多账号办法是「把整个 `welove520/` 拷一份」：路径全钉在
`paths.APP_ROOT`，配置、库、报文各一套。这能跑，但用户一句话点破了问题 ——
「配置不按文件，把以前的数据都清除，按照账号配置不同数据库」。

于是改成：**一份程序、一份配置（`config/accounts.json`）、N 个账号目录**：

    config/accounts.json                 账号表（唯一真相，含 active 与各自的 token）
    data/accounts/<account_id>/lover.sqlite3     快照 / 订单 / 策略 / 流水
    data/accounts/<account_id>/responses/        该号的原始报文
    data/accounts/<account_id>/journal/          该号的操作日志

`account_id` 从哪来
------------------
用 **`male_id`**（`panorama` 里 `msg_type=2` 的字段），它同时也是 **token 的前缀**：

    access_token = <ACCESS_TOKEN>
                   └── male_id ──┘ └──── 会话随机串 ────┘

所以**粘贴 token 就能立刻知道是哪个号**，不用先发包。这一步很关键：
拉数据之前就要把库建对，否则会拿 A 号的快照去操作 B 号的地块。

两条铁律
--------
1. **删账号不删数据**：`remove()` 只把人从注册表里摘掉，目录原样留着 ——
   误点一次不至于把几十天的快照和流水清掉；
2. **坏的注册表不能炸程序**：JSON 损坏、字段缺失一律按「空表」处理，
   宁可让用户重新粘一次 token，也不能让看板起不来。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

#: 程序根目录（本文件所在目录）—— **不 import paths**，否则 paths 与本模块循环依赖
ROOT: Path = Path(__file__).resolve().parent

#: 账号表（唯一配置源）
CONFIG_PATH: Path = ROOT / "config" / "accounts.json"
#: 账号数据根目录
ACCOUNTS_DIR: Path = ROOT / "data" / "accounts"

#: 旧版单账号凭证（只用于一次性迁移，迁移后不再写它）
LEGACY_CREDENTIALS: Path = ROOT / "config" / "credentials.local.json"

#: 账号 id 的形状：`male_id` 是纯数字，实测 15 位；放宽到 8~20 位防版本变化
ID_RE = re.compile(r"^\d{8,20}$")

#: 多开用：进程级账号覆盖（`welove520.py --account <id>` 只影响这一个进程，
#: **不改** accounts.json 里的 active —— 否则第二个窗口一开就把第一个窗口的号切走了）
ENV_ACCOUNT = "WELOVE520_ACCOUNT"

#: 探测/首拉后回填的**展示**字段。只给界面看，不参与任何「该不该收/该不该种」的判定，
#: 所以即使服务端字段改名，最坏也只是界面少一行字，不会算错账。
PROFILE_FIELDS = (
    "name", "level", "gold_coin", "rainbow_coin",
    "crops_capacity", "goods_capacity", "official_farm_id",
    "fields_count", "factories_count", "animals_count", "orders_count",
    "head_url", "last_probe_at", "last_sync_at",
)


# --------------------------------------------------------------------------- 基础读写

def _load_doc() -> dict:
    """读账号表；不存在 / 损坏 / 结构不对都返回空表（**绝不抛异常**）。

    走 `_load_raw()` 保留**所有**顶层键（比如登录偏好的 `login`）——
    否则 `_save_doc` 一落盘就把别的键抹掉了。
    """
    doc = _load_raw()
    accounts = doc.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    # 丢掉结构不对的条目，别让一行脏数据毁掉整张表
    clean = {str(k): v for k, v in accounts.items() if isinstance(v, dict)}
    out = dict(doc)                              # 保留 active/accounts 之外的顶层键
    out["active"] = str(doc.get("active") or "")
    out["accounts"] = clean
    return out


def _save_doc(doc: dict) -> None:
    """原子写：先写 `.tmp` 再替换，写到一半断电也不会留下半个 JSON。"""
    path = CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- token 解析

def normalize_token(token: object) -> str:
    """去掉首尾空白与误粘的引号/换行。"""
    return str(token or "").strip().strip('"').strip("'")


def id_from_token(token: object) -> str:
    """从 token 前缀取账号 id；认不出就返回空串。

    `<ACCESS_TOKEN>` → `703687000000001`

    只认「短横线前是 8~20 位数字」这一种形状：认不出比认错好 ——
    认错会把两个号导向同一个库，那是最难查的一类串号事故。
    """
    text = normalize_token(token)
    head = text.split("-", 1)[0]
    return head if ID_RE.match(head) else ""


def mask_token(token: object) -> str:
    """掩码显示：只留头 6 尾 4。"""
    text = normalize_token(token)
    if not text:
        return ""
    if len(text) <= 12:
        return "*" * len(text)
    return f"{text[:6]}{'*' * 8}{text[-4:]}"


# --------------------------------------------------------------------------- 账号表操作

def accounts() -> dict[str, dict]:
    """`{account_id: 记录}`（按 id 排序，界面直接按顺序列）。"""
    return dict(sorted(_load_doc()["accounts"].items()))


def get(account_id: str) -> dict | None:
    return _load_doc()["accounts"].get(str(account_id))


def active_id() -> str:
    """当前账号 id；表是空的或 active 指向不存在的号，就回落到第一个（仍没有则空串）。"""
    doc = _load_doc()
    table = doc["accounts"]
    active = doc["active"]
    if active and active in table:
        return active
    return next(iter(sorted(table)), "")


def active() -> dict | None:
    """当前账号的完整记录（含 `id` 字段），没有账号则 None。"""
    aid = active_id()
    if not aid:
        return None
    record = dict(get(aid) or {})
    record["id"] = aid
    return record or None


def override_id() -> str:
    """进程级覆盖（`--account` / `WELOVE520_ACCOUNT`）；没设或不认识就回空串。"""
    raw = str(os.environ.get(ENV_ACCOUNT) or "").strip()
    return raw if raw and raw in _load_doc()["accounts"] else ""


def resolve_active_id() -> str:
    """**这个进程**该用哪个账号：覆盖优先，其次账号表里的 active。

    多开时两个窗口各跑各的号：覆盖只活在本进程里，`config/accounts.json`
    的 `active` 不动 —— 否则第二个窗口一开，第一个窗口下次重启就换了号。
    """
    return override_id() or active_id() or "default"


def resolve_active() -> dict | None:
    aid = resolve_active_id()
    if aid == "default" or not get(aid):
        return None
    record = dict(get(aid) or {})
    record["id"] = aid
    return record


def set_active(account_id: str) -> bool:
    """切换当前账号；号不存在返回 False（不写半截状态）。"""
    doc = _load_doc()
    aid = str(account_id)
    if aid not in doc["accounts"]:
        return False
    doc["active"] = aid
    _save_doc(doc)
    return True


def upsert(account_id: str, *, token: object = None, fv: object = None,
           name: object = None, level: object = None, mp_token: object = None,
           make_active: bool = False) -> dict:
    """新增或更新一个账号；只有显式给值（非 None）的字段才会被覆盖。

    `token` 为空时保留原值 —— 用户只想改个备注名，不该把 token 弄丢。
    """
    aid = str(account_id)
    if not ID_RE.match(aid):
        raise ValueError(f"账号 id 不合法：{aid!r}（应为 token 前缀的数字）")
    doc = _load_doc()
    record = dict(doc["accounts"].get(aid) or {})
    record.setdefault("added_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    if token is not None and normalize_token(token):
        record["token"] = normalize_token(token)
    if mp_token is not None and normalize_token(mp_token):
        record["mp_token"] = normalize_token(mp_token)
    if fv is not None and str(fv).strip():
        record["fv"] = str(fv).strip()
    if name is not None and str(name).strip():
        record["name"] = str(name).strip()
    if level is not None and str(level).strip():
        record["level"] = int(level)
    record["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    doc["accounts"][aid] = record
    if make_active or not doc["active"] or doc["active"] not in doc["accounts"]:
        doc["active"] = aid
    _save_doc(doc)
    return record


def clear_token(account_id: str) -> bool:
    """清掉该账号的 token（账号与数据目录都保留，方便重新粘一个）。"""
    doc = _load_doc()
    aid = str(account_id)
    if aid not in doc["accounts"]:
        return False
    doc["accounts"][aid].pop("token", None)
    doc["accounts"][aid].pop("mp_token", None)
    _save_doc(doc)
    return True



def upsert_by_token(token: object, *, fv: object = None, name: object = None,
                    level: object = None, make_active: bool = True) -> dict:
    """按 token 直接建档（id 从 token 前缀解析）。认不出前缀时抛 ValueError。"""
    text = normalize_token(token)
    aid = id_from_token(text)
    if not aid:
        raise ValueError("认不出这个 token 的账号 id（应为 `<male_id>-<随机串>` 形状）")
    return upsert(aid, token=text, fv=fv, name=name, level=level, make_active=make_active)


def touch(account_id: str, *, name: object = None, level: object = None) -> None:
    """首拉 panorama 后回填昵称/等级（失败不抛：这只是展示信息）。"""
    try:
        if get(account_id) is None:
            return
        upsert(account_id, name=name, level=level)
    except (ValueError, OSError):
        pass


def update_profile(account_id: str, profile: dict, *, probe: bool = False) -> dict | None:
    """把探测到的账号信息写回账号表（只认 `PROFILE_FIELDS`）。

    与 `upsert` 分开是为了**白名单**：探测结果直接来自服务端报文，不能让一个
    意外字段（比如 `token`）被顺手写进注册表。`probe=True` 会同时记 `last_probe_at`。
    """
    aid = str(account_id)
    if get(aid) is None:
        return None
    clean: dict = {}
    for key, value in (profile or {}).items():
        if key not in PROFILE_FIELDS or value is None:
            continue
        if isinstance(value, bool):
            continue
        if key in ("level", "gold_coin", "rainbow_coin", "crops_capacity", "goods_capacity",
                   "official_farm_id", "fields_count", "factories_count",
                   "animals_count", "orders_count"):
            try:
                clean[key] = int(value)
            except (TypeError, ValueError):
                continue
        elif str(value).strip():
            clean[key] = str(value).strip()
    if probe:
        clean["last_probe_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if not clean:
        return get(aid)
    upsert(aid, **{k: v for k, v in clean.items() if k in ("name", "level")})
    # `upsert` 只认 name/level；其余展示字段单独合并（同样走原子写）
    doc = _load_doc()
    if aid not in doc["accounts"]:
        return None
    doc["accounts"][aid].update(clean)
    doc["accounts"][aid]["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_doc(doc)
    return dict(doc["accounts"][aid])


def remove(account_id: str, *, delete_data: bool = False) -> bool:
    """把账号移出注册表。**默认不删数据目录**（误点一次不至于清掉几十天的快照）。

    `delete_data=True` 才会连同 `data/accounts/<id>/` 一起删 —— 目前界面不提供这个入口，
    留给命令行/迁移脚本使用。
    """
    import shutil

    doc = _load_doc()
    aid = str(account_id)
    if aid not in doc["accounts"]:
        return False
    doc["accounts"].pop(aid)
    if doc["active"] == aid:
        doc["active"] = next(iter(sorted(doc["accounts"])), "")
    _save_doc(doc)
    if delete_data:
        folder = dir_of(aid)
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
    return True


# --------------------------------------------------------------------------- 目录

def dir_of(account_id: str) -> Path:
    """该账号的数据目录（`data/accounts/<id>`）。"""
    return ACCOUNTS_DIR / str(account_id)


def db_path_of(account_id: str) -> Path:
    return dir_of(account_id) / "lover.sqlite3"


def responses_dir_of(account_id: str) -> Path:
    return dir_of(account_id) / "responses"


def journal_dir_of(account_id: str) -> Path:
    return dir_of(account_id) / "journal"


def ensure_dirs(account_id: str = "") -> Path:
    """建出该账号的目录骨架（幂等），返回账号目录。"""
    aid = str(account_id or active_id() or "default")
    folder = dir_of(aid)
    for path in (folder, responses_dir_of(aid) / "live", journal_dir_of(aid)):
        path.mkdir(parents=True, exist_ok=True)
    return folder


# --------------------------------------------------------------------------- 登录偏好（启动选号）

#: 登录选号弹窗的记忆（放在 `accounts.json` 顶层 `login` 键）。
#: 为什么不放进按账号的 ui_prefs：**弹窗出现的时候还没确定要用哪个号**，
#: 而且它管的是「要不要倒计时自动登录」这件事本身 —— 是全机的选择，不是某个号的。
LOGIN_PREF_KEYS = ("auto_login", "login_seconds")


def _load_raw() -> dict:
    """读原始 JSON（保留所有顶层键）；损坏/缺失返回空 dict，绝不抛。"""
    if not CONFIG_PATH.is_file():
        return {}
    try:
        doc = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return doc if isinstance(doc, dict) else {}


def login_pref(key: str, default=None):
    """读一条登录偏好（不认识的键一律回落 default）。"""
    if key not in LOGIN_PREF_KEYS:
        return default
    login = _load_raw().get("login")
    if not isinstance(login, dict):
        return default
    value = login.get(key, default)
    return value


def set_login_pref(**patch) -> None:
    """写登录偏好（原子写，**保留** `active`/`accounts` 等其它顶层键）。"""
    doc = _load_raw()
    login = doc.get("login")
    if not isinstance(login, dict):
        login = {}
    for key, value in patch.items():
        if key in LOGIN_PREF_KEYS:
            login[key] = value
    doc["login"] = login
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


# --------------------------------------------------------------------------- 迁移

def migrate_legacy() -> str:
    """把旧版 `credentials.local.json` 里的单账号凭证迁进账号表。

    只在「账号表还没有任何账号」时动手，避免每次启动都覆盖用户的切换结果。
    返回迁移出的账号 id；没迁移返回空串。
    """
    if accounts():
        return ""
    if not Path(LEGACY_CREDENTIALS).is_file():
        return ""
    try:
        old = json.loads(Path(LEGACY_CREDENTIALS).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    token = normalize_token((old or {}).get("access_token"))
    aid = id_from_token(token)
    if not aid or not token:
        return ""
    upsert(aid, token=token, fv=(old or {}).get("fv"), make_active=True)
    return aid


def describe() -> str:
    """一行摘要，给排查用。"""
    aid = active_id()
    record = active() or {}
    return (f"账号 {aid or '（未设置）'} ｜ {record.get('name') or '未命名'}"
            f" Lv{record.get('level', '?')} ｜ 库 {db_path_of(aid) if aid else '—'} ｜ "
            f"共 {len(accounts())} 个号")


# --------------------------------------------------------------------------- 自检

def selftest() -> int:
    import tempfile

    global CONFIG_PATH, ACCOUNTS_DIR, LEGACY_CREDENTIALS

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    real = (CONFIG_PATH, ACCOUNTS_DIR, LEGACY_CREDENTIALS)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            CONFIG_PATH = root / "config" / "accounts.json"
            ACCOUNTS_DIR = root / "data" / "accounts"
            LEGACY_CREDENTIALS = root / "config" / "credentials.local.json"

            # --- token → id ---
            check("token 前缀解析出账号 id",
                  id_from_token("<ACCESS_TOKEN>") == "703687000000001")
            check("认不出的 token 不瞎猜（返回空串）",
                  id_from_token("abcdef-123") == "" and id_from_token("") == "")
            check("token 掩码只留头尾",
                  mask_token("<ACCESS_TOKEN>").startswith("703687")
                  and mask_token("<ACCESS_TOKEN>").endswith("cdef"))

            # --- 空表 ---
            check("没有配置文件时当成空表（不崩）", accounts() == {} and active_id() == "")

            # --- 建档 ---
            rec = upsert_by_token("<ACCESS_TOKEN>", name="大号", level=70)
            check("按 token 建档并回填昵称/等级",
                  rec.get("name") == "大号" and rec.get("level") == 70
                  and active_id() == "703687000000001")
            check("第二个号建档后不影响第一个",
                  upsert_by_token("<ACCESS_TOKEN>", name="小号", level=12) is not None
                  and len(accounts()) == 2)

            # --- 两个号的库确实不同 ---
            check("两个账号的库路径互不相同",
                  db_path_of("703687000000001") != db_path_of("703688000000002")
                  and db_path_of("703687000000001").name == "lover.sqlite3")

            # --- 合并语义 ---
            upsert("703687000000001", name="大号改名")
            check("只改名字不会把 token 弄丢",
                  (get("703687000000001") or {}).get("token", "").startswith("703687000000001-"),
                  str(get("703687000000001")))
            check("没给的字段保持原值（level 还在）",
                  (get("703687000000001") or {}).get("level") == 70)

            # --- 探测回填（只认白名单） ---
            update_profile("703687000000001", {
                "name": "狂吃不胖", "level": 70, "gold_coin": 72950,
                "crops_capacity": 600, "goods_capacity": 600,
                "official_farm_id": 985100000000002, "fields_count": 87,
                "token": "不该被写进来", "bogus": 1,
            }, probe=True)
            prof = get("703687000000001") or {}
            check("探测结果写回昵称/等级/金币/容量",
                  prof.get("gold_coin") == 72950 and prof.get("crops_capacity") == 600
                  and prof.get("fields_count") == 87 and prof.get("name") == "狂吃不胖",
                  str(prof))
            check("白名单之外的字段一律不写（token 没被覆盖）",
                  prof.get("token", "").startswith("703687000000001-")
                  and "bogus" not in prof, str(prof))
            check("探测时间留痕",
                  bool(prof.get("last_probe_at")), str(prof.get("last_probe_at")))

            # --- 多开：进程级覆盖 ---
            set_active("703687000000001")          # 让 active 与本进程覆盖值不同，才测得出区别
            os.environ[ENV_ACCOUNT] = "703688000000002"
            check("--account 覆盖只影响本进程，不改账号表的 active",
                  resolve_active_id() == "703688000000002" and active_id() == "703687000000001",
                  f"{resolve_active_id()} / {active_id()}")
            os.environ[ENV_ACCOUNT] = "99999999"
            check("覆盖指向不存在的号时回落到 active（不会指到空库）",
                  resolve_active_id() == "703687000000001", resolve_active_id())
            os.environ.pop(ENV_ACCOUNT, None)

            # --- 切换 ---
            check("切换账号生效", set_active("703688000000002") and active_id() == "703688000000002")
            check("切到不存在的号会被拒绝且状态不变",
                  set_active("99999999") is False and active_id() == "703688000000002")

            # --- 删除 ---
            ensure_dirs("703688000000002")
            check("删账号后目录还在（防止误删数据）",
                  remove("703688000000002") and dir_of("703688000000002").is_dir()
                  and get("703688000000002") is None)
            check("删掉当前账号后 active 自动回落到剩下的号",
                  active_id() == "703687000000001", active_id())

            # --- 坏文件 ---
            CONFIG_PATH.write_text("{ 这不是 JSON", encoding="utf-8")
            check("注册表损坏时按空表处理（看板起得来）", accounts() == {} and active_id() == "")

            # --- 迁移旧凭证 ---
            CONFIG_PATH.unlink(missing_ok=True)
            LEGACY_CREDENTIALS.parent.mkdir(parents=True, exist_ok=True)
            LEGACY_CREDENTIALS.write_text(json.dumps(
                {"access_token": "<ACCESS_TOKEN>", "fv": "3091"}),
                encoding="utf-8")
            moved = migrate_legacy()
            check("旧凭证能迁成账号（id 取自 token 前缀）",
                  moved == "703688000000002" and active_id() == "703688000000002",
                  f"{moved} / {active_id()}")
            check("迁移只发生一次（已有账号时不再覆盖）", migrate_legacy() == "")

            # --- 原子写 ---
            check("写盘后文件是合法 JSON（原子替换没留半截）",
                  isinstance(json.loads(CONFIG_PATH.read_text(encoding="utf-8")), dict))

            # --- 登录偏好（启动选号用） ---
            check("没写过的登录偏好回落默认值",
                  login_pref("auto_login", True) is True and login_pref("login_seconds", 15) == 15)
            check("不认识的登录偏好键直接回落 default", login_pref("bogus", "d") == "d")
            set_login_pref(auto_login=False, login_seconds=15)
            check("写入后能读回来", login_pref("auto_login", True) is False)
            set_active("703687000000001")     # 切号会整表重写 —— login 键必须活着
            check("切号（整表重写）不丢登录偏好",
                  login_pref("auto_login", True) is False,
                  str(json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("login")))
            set_login_pref(auto_login=True)
    finally:
        CONFIG_PATH, ACCOUNTS_DIR, LEGACY_CREDENTIALS = real

    passed = sum(1 for _n, ok, _d in checks if ok)
    for name, ok, detail in checks:
        if not ok:
            print(f"  ✗ {name}  {detail}")
    print(f"accounts 自检：{passed}/{len(checks)} 项通过")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    print(describe())
