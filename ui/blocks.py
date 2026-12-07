"""页面**基元**（不含 Qt）：卡片 / 表格 / 键值 / 说明 / 操作区 + 一堆小格式化。

2026-10-26 P3 从 `welove520.py` 搬出来。这一层是「页面计划」的积木：
每个 `page_*` 都只往列表里塞这些 dict，**一个 Qt 控件都不碰** ——
所以它能被 `--dump`（命令行）、自检、以及未来的 Web 版共用。

`welove520.py` 仍然 `from ui.blocks import *` 把名字导回来，
所以老代码/自检里 `card(...)`、`records(...)` 这些调用一个字都不用改。
"""

from __future__ import annotations

import functools
import hashlib
import json
import time
from datetime import datetime

import response_tables as tables_mod   # 列名 → 中文（`glossary()` 用）


MAX_TABLE_ROWS = 300        # 单表最多渲染行数（超出截断并在表下注明）

MAX_CARD_LINES = 6          # 一张卡片最多列几行明细

#: 折叠能力**下线**（2026-10-30 用户：「所有界面不收缩」）。
#:
#: 三个区块工厂仍然收 `collapsible` 参数 —— 调用点有 40 多处，逐个删只会制造无谓 diff，
#: 而且哪天用户又要折叠，翻回来只需把这一个常量改成 True。真正的含义是：
#: **任何区块都不再「点标题才展开」**，页面上有什么就直接铺开什么。
FOLD_ENABLED = False

def num(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None

def s(value: object, dash: str = "—") -> str:
    """值 → 单元格文字（None/空 → 破折号，布尔 → 是/否）。"""
    if value is None or value == "":
        return dash
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)

@functools.lru_cache(maxsize=8192)
def _fmt_ts_cached(seconds: int, dash: str) -> str:
    """`fmt_ts` 的记忆化内核：**入参是整秒**，输出精度是「分」。

    为什么要缓存（2026-11-26 实测）：`fmt_ts` 在农田页一次重算里被调 **385 次**，
    每次 `datetime.strftime` 约 30 微秒 → 单次重算白烧 **12 毫秒**，而「每秒一拍」
    每拍都要走一遍。而且它只精确到分钟 —— 同一批时间戳在整整一分钟内的输出完全一样。
    输出只取决于 `(整秒, dash)`，所以缓存是纯函数记忆化，不会读到旧值。
    """
    try:
        return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return dash

def fmt_ts(value: object, dash: str = "—") -> str:
    """毫秒/秒时间戳 → `2026-10-16 14:43`（-1、0 视为「无」）。"""
    milliseconds = num(value)
    if milliseconds is None or milliseconds <= 0:
        return dash
    seconds = milliseconds / 1000 if milliseconds > 1e11 else milliseconds
    # 进缓存键前取整（输出本来就只到分钟，截掉亚秒不改变结果）
    return _fmt_ts_cached(int(seconds), dash)

def fmt_dur(milliseconds: object) -> str:
    """时长 → `1 分 30 秒` / `2 小时 5 分` / `3 天 4 小时`。"""
    milliseconds = num(milliseconds)
    if milliseconds is None:
        return "—"
    seconds = int(abs(milliseconds) // 1000)
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    if seconds < 86400:
        return f"{seconds // 3600} 小时 {(seconds % 3600) // 60} 分"
    return f"{seconds // 86400} 天 {(seconds % 86400) // 3600} 小时"

def fmt_left(value: object, dash: str = "—") -> str:
    """`left_time` 语义：**<=0 表示已完成/可收取**，正数是剩余毫秒（见 catalog 术语表）。"""
    milliseconds = num(value)
    if milliseconds is None:
        return dash
    if milliseconds <= 0:
        return "可收取"
    return "剩余 " + fmt_dur(milliseconds)

def messages_of(doc: object) -> list[dict]:
    if isinstance(doc, dict) and isinstance(doc.get("messages"), list):
        return [m for m in doc["messages"] if isinstance(m, dict)]
    return []

TONE = {
    "ok": "background:#EAF3DE;color:#27500A;border:0.5px solid #97C459;",
    "warn": "background:#FAEEDA;color:#633806;border:0.5px solid #EF9F27;",
    "info": "background:#E6F1FB;color:#0C447C;border:0.5px solid #85B7EB;",
    "bad": "background:#FCEBEB;color:#A32D2D;border:0.5px solid #F09595;",
    "idle": "background:#F1EFE8;color:#5F5E5A;border:0.5px solid #D3D1C7;",
}

def card(title: str, sub: str = "", tag: tuple | None = None, lines: tuple = (),
         tip: str = "", action: dict | None = None) -> dict:
    out = {"kind": "card", "title": s(title), "sub": sub,
           "tag": (tag[0], TONE.get(tag[1], TONE["idle"])) if tag else None,
           "lines": [line for line in lines if line], "tip": tip}
    if action:
        # 可点卡片：整卡一处点击 = 发这条操作（渲染层把它接到 action_requested）。
        # 神秘商店的「点物品卡 = 加入 / 移出兑换名单」从这里进来。
        out["action"] = dict(action)
    return out

def cards(title: str, items: list[dict], note: str = "",
          collapsible: bool = False) -> dict:
    return {"kind": "cards", "title": title, "cards": items, "note": note,
            "collapsible": bool(collapsible) and FOLD_ENABLED}

def todo_block(lines: list[str], title: str = "待办（这一页现在能做什么）") -> dict:
    """「待办」区块（2026-10-26 P1）：把通道探针的结论**上浮到页首**。

    内容全部来自 `probe_lane()`（每 2 秒本地算一次、0 发包），所以这里既不是新判据、
    也不会额外发请求 —— 只是把「写进 lane_log 的那句话」摆到用户眼前。
    最多列 5 条，多的收成一行「还有 N 条」。
    """
    items = [card(text, "", ("现在就能做", "ok"), []) for text in lines[:5]]
    if len(lines) > 5:
        items.append(card(f"……还有 {len(lines) - 5} 条", "", ("其余看下方", "idle"), []))
    return cards(title, items)

TABLE_AUTO_FOLD_ROWS = 20

def table(title: str, headers: list[str], rows: list[list[str]], note: str = "",
          filterable: bool = True, collapsible: bool | None = None,
          primary: bool = False, tall: bool = False) -> dict:
    """一张表。**不再自动折叠**（2026-10-30 用户：「所有界面不收缩」）。

    以前 `collapsible=None` 会按行数自动折（≥`TABLE_AUTO_FOLD_ROWS`）—— 那条规则连同
    「点标题才展开」一起下线了；`collapsible` 参数留着只是为了不动 40 多个调用点。
    `primary` 仍然标记「这页的主题表」，供运营视角区分核心视图与附表。

    `tall=True` = **整页摊开**（2026-10-31 用户：「界面展开，不做成滚轮」）：
    表格高度按行数撑满，表内不再出现竖向滚动条 —— 跟着页面一起滚（鸟巢的 65 巢就用它）。
    """
    return {"kind": "table", "title": title, "headers": headers, "rows": rows,
            "note": note, "filterable": filterable,
            "collapsible": bool(collapsible) and FOLD_ENABLED,
            "primary": bool(primary), "tall": bool(tall)}

def kv(title: str, pairs: list[tuple[str, str, str]], collapsible: bool = False) -> dict:
    return {"kind": "kv", "title": title, "pairs": pairs,
            "collapsible": bool(collapsible) and FOLD_ENABLED}

def note(text: str) -> dict:
    return {"kind": "note", "text": text}

def actions(title: str, rows: list[dict], note: str = "") -> dict:
    """操作区块：一行 = 说明 + 可选输入（下拉）+ 按钮（见 `actions_mod.ops_rows`）。

    这一块是**看板从「只读浏览」变成「能干活」**的那个零件 —— 行的内容由操作层给，
    渲染层只负责画与把点击变成 `PageView.action_requested(action)` 信号；
    真正的预演/校验/发包/回写全在 `lover_actions` 里，界面一行请求拼装都没有。
    """
    return {"kind": "actions", "title": title, "rows": rows, "note": note}

def page(pid: str, title: str, group: str, badge: str, blocks: list[dict]) -> dict:
    return {"id": pid, "title": title, "group": group, "badge": badge,
            "blocks": [block for block in blocks if block]}

def fld(cn: str, key: str = "") -> str:
    """字段名/列名 = `中文（原生键）`，例如 `作物（plant_item_id）`。

    统一走这一个函数，是为了让看板上每个值都能直接对回原始 JSON 的字段名 ——
    调试时不用再去猜「剩余」到底是 left_time 还是 time_left。
    中文名缺失、中文名里已经含这个键、或两者相同时只留一个，避免 `item_id（item_id）`。
    """
    cn = (cn or "").strip()
    key = (key or "").strip()
    if not cn:
        return key
    if not key or key in cn:
        return cn
    return f"{cn}（{key}）"

def titled(cat, item_id: object, server_name: str = "") -> str:
    """卡片标题用：`道具名 #原生ID`（例 `玉米 #201002`），与 JSON 里那一行对得上号。

    `item_name()` 已经把这个 ID 写在名字里时（⚠ 未译名那种）不再重复拼。
    """
    name = item_name(cat, item_id, server_name)
    text = s(item_id, "")
    if not text or text in name:
        return name
    return f"{name} #{text}"

def item_name(cat, item_id: object, server_name: str = "") -> str:
    """道具名：配置表优先，配置表没有时退回服务端自带名，最后标 ⚠。"""
    resolved = cat.name(item_id)
    if resolved:
        return resolved
    if server_name:
        return f"{server_name}（服务端）"
    try:
        key = int(item_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return s(item_id)
    if 100000 <= key <= 999999:
        return f"⚠{key}（配置表无此 ID）"
    return f"{key}"

def kv_pairs(cat, mapping: dict, skip: tuple = ()) -> list[tuple[str, str, str]]:
    """标量映射 → 键值行：首列是 `中文（原生键）`，没有中文名时就是原生键。"""
    return [(fld(glossary(cat, key), key), "", s(value))
            for key, value in mapping.items() if key not in skip]

def records(rows: object) -> list[dict]:
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

def _digest(payload: object) -> str:
    """稳定指纹：同一份数据必得同一个串（key 排序 + 非 JSON 类型转字符串）。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.blake2b(text.encode("utf-8"), digest_size=10).hexdigest()

def _card_payload(entry: dict) -> list:
    return [entry.get("title"), entry.get("sub"), list(entry.get("lines") or ()),
            list(entry.get("tag") or ()), entry.get("tip")]

def block_payload(block: dict) -> object:
    """区块的「内容」（不含布局参数）—— 指纹与补丁都按这个口径比。"""
    kind = block.get("kind")
    if kind == "note":
        return [kind, block.get("text")]
    if kind == "card":
        return [kind, _card_payload(block)]
    if kind == "cards":
        return [kind, block.get("title"), block.get("note"),
                [_card_payload(entry) for entry in block.get("cards") or []]]
    if kind == "table":
        return [kind, block.get("title"), list(block.get("headers") or ()),
                [list(row) for row in block.get("rows") or ()], block.get("note")]
    if kind == "kv":
        return [kind, block.get("title"),
                [[key, note, value] for key, note, value in block.get("pairs") or []]]
    if kind == "actions":
        # 指纹看「这一行还是不是原来那行 + 按钮还一不一样 + 文案」：
        # 同一块地里作物成熟了（hint/caption 变）算 patched，行集合变了才算结构变化。
        return [kind, block.get("title"), block.get("note"),
                [[row.get("key"), row.get("caption"), row.get("hint"), row.get("tone"),
                  [[i.get("id"), i.get("value"), [o.get("value") for o in i.get("options") or []]]
                   for i in row.get("inputs") or []],
                  [[b.get("label"), b.get("enabled"), b.get("tone"), b.get("action")]
                   for b in row.get("buttons") or []]]
                 for row in block.get("rows") or []]]
    if kind == "raw":
        return [kind, block.get("title"),
                [[entry.get("label"), entry.get("json"), entry.get("parsed")]
                 for entry in block.get("segments") or []]]
    return [kind, _digest(block)]

def block_signature(block: dict) -> str:
    return _digest(block_payload(block))

def page_signature(item: dict) -> str:
    """整页指纹：一样就说明「这一页一个字都不用改」，零成本跳过。"""
    return _digest([item.get("id"), item.get("title"), item.get("group"), item.get("badge"),
                    [block_signature(block) for block in item.get("blocks") or []]])

def page_skeleton(item: dict) -> list:
    """页面的**结构**（区块种类序列）—— 结构不一致就只能重建这一页。"""
    return [str(block.get("kind")) for block in item.get("blocks") or []]


def glossary(cat, key: str) -> str:
    """列名 → 中文注释（复用 response_tables 的映射，避免两份实现漂移）。"""
    return tables_mod.COLUMN_CN.get(key) or cat.glossary.get(key) or ""
